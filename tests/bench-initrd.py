#!/usr/bin/env python3
"""Benchmark boot speed and size of systemd initrd vs rooster initrd."""

from __future__ import annotations

import argparse
import json
import os
import pty
import re
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

FATAL_RE = re.compile(
    r"You are in emergency mode|Give root password for maintenance|"
    r"Please configure the system|Kernel panic|Timed out waiting for device|"
    r"Failed to start .*systemd-repart\.service|rooster: boot failed:"
)
PROMPT_RE = re.compile(
    rb"(?i)(?:enter new passphrase|confirm passphrase|enter passphrase)[^:\r\n]*:"
)
ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
LUKS_PASSPHRASE = "ci-test-passphrase"
SSH_KEY_PATH = Path("/tmp/bench_id_ed25519")
OVMF_CODE_PATH = Path("/usr/share/OVMF/OVMF_CODE_4M.fd")
OVMF_VARS_PATH = Path("/usr/share/OVMF/OVMF_VARS_4M.fd")


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    capture_output: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=capture_output,
        check=check,
    )


def get_git_short_sha(repo_dir: Path) -> str:
    res = run_cmd(
        ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return "unknown"


def get_cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


def generate_shared_ssh_key() -> Path:
    for p in (SSH_KEY_PATH, Path(f"{SSH_KEY_PATH}.pub")):
        if p.exists():
            p.unlink()
    run_cmd(["ssh-keygen", "-q", "-t", "ed25519", "-f", str(SSH_KEY_PATH), "-N", ""])
    return Path(f"{SSH_KEY_PATH}.pub")


def disable_profiles_in_mkosi_conf(mkosi_conf: Path) -> None:
    lines = mkosi_conf.read_text(encoding="utf-8").splitlines(keepends=True)
    filtered = [line for line in lines if not re.match(r"^\s*Profiles\s*=", line)]
    mkosi_conf.write_text("".join(filtered), encoding="utf-8")


def get_image_id(repo_dir: Path) -> str:
    res = run_cmd(["mkosi", "summary", "--json"], cwd=repo_dir, capture_output=True)
    data = json.loads(res.stdout)
    for img in data.get("Images", []):
        if img.get("Image") == "main":
            image_id = img.get("ImageId")
            if image_id:
                return str(image_id)
    raise RuntimeError(f"Could not determine main ImageId from mkosi summary in {repo_dir}")


def get_initrd_section_bytes(uki_path: Path) -> int | None:
    try:
        import pefile  # type: ignore

        pe = pefile.PE(str(uki_path), fast_load=True)
        try:
            for section in pe.sections:
                name = section.Name.rstrip(b"\x00").decode("ascii", errors="ignore")
                if name == ".initrd":
                    size = int(section.Misc_VirtualSize) or int(section.SizeOfRawData)
                    return size
        finally:
            pe.close()
    except Exception:
        pass

    res = run_cmd(["objdump", "-h", str(uki_path)], capture_output=True, check=False)
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] == ".initrd":
                try:
                    return int(parts[2], 16)
                except ValueError:
                    pass
    return None


def read_root_slot_size_mib(repo_dir: Path) -> int:
    conf = repo_dir / "mkosi.slot-size.conf"
    if conf.is_file():
        for line in conf.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^Environment=ROOT_SLOT_SIZE_MIB=([0-9]+)$", line.strip())
            if m:
                return int(m.group(1))
    return 2048


def partition_disk_offline(disk_path: Path, repo_dir: Path, profile: str) -> None:
    root_slot_mib = read_root_slot_size_mib(repo_dir)
    verity_mib = max(16, (root_slot_mib + 63) // 64)

    repart_dir = Path(tempfile.mkdtemp(prefix="bench-repart-"))
    pass_file: Path | None = None
    loop_dev = ""
    try:
        (repart_dir / "00-esp.conf").write_text(
            "[Partition]\nType=esp\nSizeMinBytes=512M\nSizeMaxBytes=1G\n",
            encoding="utf-8",
        )
        (repart_dir / "10-root-verity-sig.conf").write_text(
            "[Partition]\nType=root-verity-sig\nReadOnly=yes\nSizeMinBytes=16K\nSizeMaxBytes=16K\n",
            encoding="utf-8",
        )
        (repart_dir / "11-root-verity.conf").write_text(
            f"[Partition]\nType=root-verity\nReadOnly=yes\nSizeMinBytes={verity_mib}M\nSizeMaxBytes={verity_mib}M\n",
            encoding="utf-8",
        )
        (repart_dir / "12-root.conf").write_text(
            f"[Partition]\nType=root\nReadOnly=yes\nSizeMinBytes={root_slot_mib}M\nSizeMaxBytes={root_slot_mib}M\n",
            encoding="utf-8",
        )
        (repart_dir / "20-root-verity-sig.conf").write_text(
            "[Partition]\nType=root-verity-sig\nLabel=_empty\nReadOnly=yes\nSizeMinBytes=16K\nSizeMaxBytes=16K\n",
            encoding="utf-8",
        )
        (repart_dir / "21-root-verity.conf").write_text(
            f"[Partition]\nType=root-verity\nLabel=_empty\nReadOnly=yes\nSizeMinBytes={verity_mib}M\nSizeMaxBytes={verity_mib}M\n",
            encoding="utf-8",
        )
        (repart_dir / "22-root.conf").write_text(
            f"[Partition]\nType=root\nLabel=_empty\nReadOnly=yes\nSizeMinBytes={root_slot_mib}M\nSizeMaxBytes={root_slot_mib}M\n",
            encoding="utf-8",
        )

        repart_cmd = [
            "sudo",
            "systemd-repart",
            "--dry-run=no",
            f"--definitions={repart_dir}",
        ]
        encrypt_line = ""
        if profile == "ssh-var-luks":
            fd, pass_name = tempfile.mkstemp(prefix="bench-luks-pass-")
            pass_file = Path(pass_name)
            os.chmod(pass_file, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(LUKS_PASSPHRASE)
            encrypt_line = "Encrypt=key-file\n"
            repart_cmd.append(f"--key-file={pass_file}")

        (repart_dir / "50-var.conf").write_text(
            "[Partition]\n"
            "Type=var\n"
            "Label=var\n"
            "Format=xfs\n"
            f"{encrypt_line}"
            "SizeMinBytes=300M\n"
            "GrowFileSystem=yes\n"
            "MakeDirectories=/home /opt /roothome /mnt /srv\n",
            encoding="utf-8",
        )

        loop_res = run_cmd(
            ["sudo", "losetup", "-Pf", "--show", str(disk_path)], capture_output=True
        )
        loop_dev = loop_res.stdout.strip()
        repart_cmd.append(loop_dev)
        run_cmd(repart_cmd)
    finally:
        if loop_dev:
            run_cmd(["sudo", "losetup", "-d", loop_dev], check=False)
        if pass_file and pass_file.exists():
            pass_file.unlink()
        shutil.rmtree(repart_dir, ignore_errors=True)


def prepare_candidate(
    name: str,
    repo_dir: Path,
    work_dir: Path,
    ssh_pub_key: Path,
    profile: str,
    *,
    rooster_debug: bool = False,
) -> dict[str, Any]:
    print(f"\n=== Preparing candidate: {name} ({repo_dir}) ===", flush=True)
    sha = get_git_short_sha(repo_dir)

    if profile == "none":
        disable_profiles_in_mkosi_conf(repo_dir / "mkosi.conf")

    if not (repo_dir / "mkosi.key").exists() or not (repo_dir / "mkosi.crt").exists():
        run_cmd(["mkosi", "genkey"], cwd=repo_dir)

    root_auth_dir = repo_dir / "mkosi.extra/usr/share/dmfl/ssh-authorized-keys/root"
    root_auth_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(root_auth_dir, 0o755)
    root_auth_file = root_auth_dir / "authorized_keys"
    shutil.copyfile(ssh_pub_key, root_auth_file)
    os.chmod(root_auth_file, 0o644)

    if profile == "ssh-var-luks":
        efi_unlock_dir = repo_dir / "mkosi.extra/efi/unlock"
        efi_unlock_dir.mkdir(parents=True, exist_ok=True)
        efi_auth_file = efi_unlock_dir / "authorized_keys"
        shutil.copyfile(ssh_pub_key, efi_auth_file)
        os.chmod(efi_auth_file, 0o644)

    conf_d = repo_dir / "mkosi.conf.d"
    conf_d.mkdir(parents=True, exist_ok=True)
    cmdline = (
        "console=ttyS0,115200n8 rooster.debug printk.devkmsg=on"
        if (name == "rooster" and rooster_debug)
        else "console=ttyS0,115200n8"
    )
    (conf_d / "99-bench.conf").write_text(
        f"[Content]\nKernelCommandLine={cmdline}\n",
        encoding="utf-8",
    )

    image_id = get_image_id(repo_dir)

    build_start = time.monotonic()
    run_cmd(["sudo", "mkosi", "--image-version=1.0.0", "--force", "build"], cwd=repo_dir)
    build_duration_s = time.monotonic() - build_start

    output_dir = repo_dir / "mkosi.output"
    run_cmd(["sudo", "chown", "-R", f"{os.getuid()}:{os.getgid()}", str(output_dir)])

    uki_path = output_dir / f"{image_id}_1.0.0_x86-64.efi"
    raw_zst_path = output_dir / f"{image_id}_1.0.0_x86-64.raw.zst"
    if not uki_path.is_file():
        raise FileNotFoundError(f"Expected UKI not found: {uki_path}")
    if not raw_zst_path.is_file():
        raise FileNotFoundError(f"Expected disk image not found: {raw_zst_path}")

    uki_size_bytes = uki_path.stat().st_size
    initrd_section_bytes = get_initrd_section_bytes(uki_path)

    disk_path = work_dir / f"{name}-disk.raw"
    run_cmd(["zstd", "-d", "-f", str(raw_zst_path), "-o", str(disk_path)])
    shutil.rmtree(output_dir, ignore_errors=True)

    run_cmd(["qemu-img", "resize", "-f", "raw", str(disk_path), "+6G"])
    partition_disk_offline(disk_path, repo_dir, profile)

    ovmf_vars = work_dir / f"{name}-ovmf_vars.fd"
    shutil.copyfile(OVMF_VARS_PATH, ovmf_vars)

    print(
        f"[{name}] sha={sha} build={build_duration_s:.2f}s "
        f"uki={uki_size_bytes}B initrd_section={initrd_section_bytes}B",
        flush=True,
    )
    return {
        "name": name,
        "sha": sha,
        "image_id": image_id,
        "disk_path": disk_path,
        "ovmf_vars": ovmf_vars,
        "build_duration_s": build_duration_s,
        "uki_size_bytes": uki_size_bytes,
        "initrd_section_bytes": initrd_section_bytes,
        "systemd_analyze": None,
        "systemd_analyze_blame": None,
        "systemd_analyze_critical_chain": None,
        "rooster_timings": None,
        "systemd_analyze_from_timed": False,
        "worst_userspace_iter": None,
        "worst_userspace_ms": None,
        "worst_systemd_analyze": None,
        "worst_systemd_analyze_blame": None,
        "worst_systemd_analyze_critical_chain": None,
        "runs": [],
    }


def ssh_base_args(tty: bool = False) -> list[str]:
    args = ["ssh"]
    if tty:
        args.append("-tt")
    args.extend(
        [
            "-i",
            str(SSH_KEY_PATH),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=1",
            "-o",
            "BatchMode=yes",
            "-o",
            "LogLevel=ERROR",
            "-p",
            "2222",
            "root@127.0.0.1",
        ]
    )
    return args


def check_serial_fatal(serial_log: Path) -> None:
    if not serial_log.exists():
        return
    text = serial_log.read_text(encoding="utf-8", errors="replace")
    m = FATAL_RE.search(text)
    if m:
        tail = "\n".join(text.splitlines()[-40:])
        raise RuntimeError(
            f"Fatal boot state detected in {serial_log} ({m.group(0)}):\n{tail}"
        )


def unlock_var_ssh_timed(
    serial_log: Path, timeout_s: float = 90.0
) -> tuple[float, float]:
    deadline = time.monotonic() + timeout_s
    cmd = ssh_base_args(tty=True)

    while time.monotonic() < deadline:
        check_serial_fatal(serial_log)
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            cmd,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)

        buf = b""
        answered = 0
        t_first_prompt: float | None = None
        eof = False

        try:
            attempt_deadline = min(deadline, time.monotonic() + 45.0)
            while time.monotonic() < attempt_deadline:
                check_serial_fatal(serial_log)
                r, _, _ = select.select([master], [], [], 0.1)
                if not r:
                    if proc.poll() is not None:
                        eof = True
                        break
                    continue
                try:
                    data = os.read(master, 4096)
                except OSError:
                    eof = True
                    break
                if not data:
                    eof = True
                    break
                buf = ANSI_RE.sub(b"", buf + data)
                if PROMPT_RE.search(buf):
                    if t_first_prompt is None:
                        t_first_prompt = time.monotonic()
                    os.write(master, (LUKS_PASSPHRASE + "\n").encode())
                    answered += 1
                    buf = b""
        finally:
            os.close(master)
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)

        if answered > 0 and eof and t_first_prompt is not None:
            return t_first_prompt, time.monotonic()
        if answered > 0 and not eof:
            raise RuntimeError(
                f"Timed out waiting for switch-root EOF after answering passphrase ({serial_log})"
            )
        time.sleep(0.1)

    tail = ""
    if serial_log.exists():
        tail = "\n".join(serial_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
    raise RuntimeError(f"Timed out unlocking /var via SSH ({serial_log}):\n{tail}")


def wait_guest_ssh(serial_log: Path, timeout_s: float = 90.0) -> float:
    deadline = time.monotonic() + timeout_s
    cmd = [*ssh_base_args(), "true"]
    while time.monotonic() < deadline:
        check_serial_fatal(serial_log)
        res = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
        )
        if res.returncode == 0:
            return time.monotonic()
        time.sleep(0.1)

    tail = ""
    if serial_log.exists():
        tail = "\n".join(serial_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
    raise RuntimeError(f"Timed out waiting for guest SSH ({serial_log}):\n{tail}")


def fetch_systemd_timestamps(
    serial_log: Path, timeout_s: float = 60.0
) -> dict[str, int]:
    props = [
        "FirmwareTimestampMonotonic",
        "LoaderTimestampMonotonic",
        "KernelTimestampMonotonic",
        "InitRDTimestampMonotonic",
        "UserspaceTimestampMonotonic",
        "FinishTimestampMonotonic",
    ]
    show_cmd = ["systemctl", "show", "--value"]
    for prop in props:
        show_cmd.extend(["-p", prop])
    cmd = [*ssh_base_args(), " ".join(show_cmd)]

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        check_serial_fatal(serial_log)
        res = subprocess.run(cmd, text=True, capture_output=True, check=False)
        if res.returncode == 0:
            lines = [line.strip() for line in res.stdout.splitlines() if line.strip() != ""]
            if len(lines) == len(props):
                values = {prop: int(val) for prop, val in zip(props, lines)}
                if values["FinishTimestampMonotonic"] > 0:
                    return values
        time.sleep(0.2)

    raise RuntimeError(f"Timed out waiting for FinishTimestampMonotonic > 0 ({serial_log})")


def fetch_systemd_analyze() -> str | None:
    res = subprocess.run(
        [*ssh_base_args(), "SYSTEMD_COLORS=0 systemd-analyze --no-pager"],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return None


def fetch_systemd_analyze_blame(limit: int = 25) -> str | None:
    res = subprocess.run(
        [*ssh_base_args(), "SYSTEMD_COLORS=0 systemd-analyze blame --no-pager"],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode == 0:
        lines = [line for line in res.stdout.splitlines() if line.strip()]
        if lines:
            return "\n".join(lines[:limit])
    return None


def fetch_systemd_analyze_critical_chain() -> str | None:
    res = subprocess.run(
        [*ssh_base_args(), "SYSTEMD_COLORS=0 systemd-analyze critical-chain --no-pager"],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return None


def fetch_rooster_timings() -> str | None:
    res = subprocess.run(
        [*ssh_base_args(), "dmesg || journalctl -k --no-pager"],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode == 0:
        lines = [
            line for line in res.stdout.splitlines() if "rooster: timing:" in line
        ]
        if lines:
            return "\n".join(lines)
    return None


def poweroff_qemu(proc: subprocess.Popen[bytes]) -> None:
    subprocess.run(
        [*ssh_base_args(), "systemctl poweroff"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=10,
    )
    try:
        proc.wait(timeout=45)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def run_single_boot(
    cand: dict[str, Any],
    run_idx: int,
    profile: str,
    logs_dir: Path,
    work_dir: Path,
    *,
    is_warmup: bool = False,
) -> dict[str, Any]:
    name = cand["name"]
    serial_log = logs_dir / f"{name}-iter{run_idx}.log"
    serial_sock = work_dir / f"{name}-iter{run_idx}.sock"
    if serial_log.exists():
        serial_log.unlink()
    if serial_sock.exists():
        serial_sock.unlink()

    qemu_cmd = [
        "qemu-system-x86_64",
        "-enable-kvm",
        "-cpu",
        "host",
        "-m",
        "2G",
        "-smp",
        "2",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={OVMF_CODE_PATH}",
        "-drive",
        f"if=pflash,format=raw,file={cand['ovmf_vars']}",
        "-drive",
        f"file={cand['disk_path']},format=raw,if=virtio",
        "-net",
        "nic,model=virtio",
        "-device",
        "i6300esb",
        "-watchdog-action",
        "reset",
        "-net",
        "user,hostfwd=tcp:127.0.0.1:2222-:2222",
        "-display",
        "none",
        "-monitor",
        "none",
        "-chardev",
        f"socket,id=ser0,path={serial_sock},server=on,wait=off,logfile={serial_log},logappend=on",
        "-serial",
        "chardev:ser0",
        "-no-reboot",
    ]

    t_start = time.monotonic()
    proc = subprocess.Popen(
        qemu_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        t_unlock_prompt: float | None = None
        t_unlock_done: float | None = None
        if profile == "ssh-var-luks":
            t_unlock_prompt, t_unlock_done = unlock_var_ssh_timed(serial_log)

        t_ssh_ready = wait_guest_ssh(serial_log)
        ts = fetch_systemd_timestamps(serial_log)
        userspace_us = ts["UserspaceTimestampMonotonic"]
        initrd_us = ts["InitRDTimestampMonotonic"]
        finish_us = ts["FinishTimestampMonotonic"]
        userspace_ms = (finish_us - userspace_us) / 1000.0

        if not is_warmup:
            is_first = not cand.get("systemd_analyze_from_timed")
            prev_worst = cand.get("worst_userspace_ms")
            is_worst = prev_worst is None or userspace_ms > prev_worst
            if is_first or is_worst:
                analyze_out = fetch_systemd_analyze()
                blame_out = fetch_systemd_analyze_blame()
                chain_out = fetch_systemd_analyze_critical_chain()
                if is_first:
                    cand["systemd_analyze"] = analyze_out
                    cand["systemd_analyze_blame"] = blame_out
                    cand["systemd_analyze_critical_chain"] = chain_out
                    if name == "rooster":
                        cand["rooster_timings"] = fetch_rooster_timings()
                    cand["systemd_analyze_from_timed"] = True
                if is_worst:
                    cand["worst_userspace_iter"] = run_idx
                    cand["worst_userspace_ms"] = userspace_ms
                    cand["worst_systemd_analyze"] = analyze_out
                    cand["worst_systemd_analyze_blame"] = blame_out
                    cand["worst_systemd_analyze_critical_chain"] = chain_out

        poweroff_qemu(proc)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if serial_sock.exists():
            serial_sock.unlink()

    metrics: dict[str, Any] = {
        "iter": run_idx,
        "pre_userspace_ms": userspace_us / 1000.0,
        "initrd_systemd_ms": (
            (userspace_us - initrd_us) / 1000.0 if initrd_us > 0 else None
        ),
        "userspace_ms": userspace_ms,
        "kernel_to_finish_ms": finish_us / 1000.0,
        "host_unlock_prompt_ms": (
            (t_unlock_prompt - t_start) * 1000.0 if t_unlock_prompt is not None else None
        ),
        "host_unlock_done_ms": (
            (t_unlock_done - t_start) * 1000.0 if t_unlock_done is not None else None
        ),
        "host_ssh_ready_ms": (t_ssh_ready - t_start) * 1000.0,
        "raw_timestamps_us": ts,
    }
    return metrics


def summarize_metric(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {
        "median": statistics.median(values),
        "mean": statistics.mean(values),
        "min": min(values),
        "max": max(values),
        "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
    }


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "n/a"
    return f"{n / (1024 * 1024):.2f} MiB ({n:,} B)"


def fmt_ms(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"{val:.1f} ms"


def fmt_delta_ms(sys_val: float | None, roo_val: float | None) -> str:
    if sys_val is None or roo_val is None:
        return "n/a"
    diff = roo_val - sys_val
    pct = (diff / sys_val * 100.0) if sys_val > 0 else 0.0
    sign = "+" if diff >= 0 else ""
    return f"{sign}{diff:.1f} ms ({sign}{pct:.1f}%)"


def fmt_speedup(sys_val: float | None, roo_val: float | None) -> str:
    if sys_val is None or roo_val is None or roo_val <= 0:
        return "n/a"
    return f"{sys_val / roo_val:.2f}x"


def build_report(
    systemd_cand: dict[str, Any],
    rooster_cand: dict[str, Any],
    profile: str,
    iterations: int,
    warmup: int,
) -> tuple[str, dict[str, Any]]:
    metric_defs = [
        ("pre_userspace_ms", "Pre-userspace (kernel + initrd)"),
        ("initrd_systemd_ms", "Initrd systemd phase"),
        ("userspace_ms", "Userspace (PID 1 to finish)"),
        ("kernel_to_finish_ms", "Kernel to finish (total)"),
    ]
    if profile == "ssh-var-luks":
        metric_defs.extend(
            [
                ("host_unlock_prompt_ms", "Host QEMU to unlock SSH prompt"),
                ("host_unlock_done_ms", "Host QEMU to unlock done"),
            ]
        )
    metric_defs.append(("host_ssh_ready_ms", "Host QEMU to guest SSH ready"))

    summary: dict[str, dict[str, Any]] = {"systemd": {}, "rooster": {}}
    for cand_key, cand in (("systemd", systemd_cand), ("rooster", rooster_cand)):
        for m_key, _ in metric_defs:
            vals = [
                float(r[m_key]) for r in cand["runs"] if r.get(m_key) is not None
            ]
            summary[cand_key][m_key] = summarize_metric(vals)

    cpu_model = get_cpu_model()
    lines: list[str] = [
        "# Initrd Benchmark: systemd vs rooster",
        "",
        f"- **Profile**: `{profile}`",
        f"- **Iterations**: `{iterations}` timed (`{warmup}` warmup discarded)",
        f"- **systemd ref**: `{systemd_cand['sha']}` (ImageId `{systemd_cand['image_id']}`)",
        f"- **rooster ref**: `{rooster_cand['sha']}` (ImageId `{rooster_cand['image_id']}`)",
        f"- **Host CPU**: `{cpu_model}` (QEMU KVM `-cpu host -m 2G -smp 2`)",
        "",
        "## Build & Size Comparison",
        "",
        "| Metric | systemd initrd | rooster initrd | Delta (rooster - systemd) | Ratio |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]

    sys_build = systemd_cand["build_duration_s"]
    roo_build = rooster_cand["build_duration_s"]
    build_diff = roo_build - sys_build
    build_pct = (build_diff / sys_build * 100.0) if sys_build > 0 else 0.0
    lines.append(
        f"| Image build time | {sys_build:.1f} s | {roo_build:.1f} s | "
        f"{build_diff:+.1f} s ({build_pct:+.1f}%) | {sys_build / roo_build:.2f}x |"
        if roo_build > 0
        else f"| Image build time | {sys_build:.1f} s | {roo_build:.1f} s | n/a | n/a |"
    )

    for label, key in (
        ("UKI `.efi` size", "uki_size_bytes"),
        ("UKI `.initrd` section size", "initrd_section_bytes"),
    ):
        s_val = systemd_cand.get(key)
        r_val = rooster_cand.get(key)
        if s_val is not None and r_val is not None and s_val > 0 and r_val > 0:
            diff_b = r_val - s_val
            diff_pct = diff_b / s_val * 100.0
            diff_str = f"{diff_b / (1024 * 1024):+.2f} MiB ({diff_pct:+.1f}%)"
            ratio_str = f"{s_val / r_val:.2f}x"
        else:
            diff_str = "n/a"
            ratio_str = "n/a"
        lines.append(
            f"| {label} | {fmt_bytes(s_val)} | {fmt_bytes(r_val)} | {diff_str} | {ratio_str} |"
        )

    lines.extend(
        [
            "",
            "## Boot Speed Comparison",
            "",
            "| Metric | systemd median (mean, min–max) | rooster median (mean, min–max) | Delta (rooster - systemd) | Speedup |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )

    for m_key, label in metric_defs:
        s_stat = summary["systemd"].get(m_key)
        r_stat = summary["rooster"].get(m_key)

        def fmt_cell(st: dict[str, float] | None) -> str:
            if st is None:
                return "n/a"
            return (
                f"**{st['median']:.1f} ms** "
                f"({st['mean']:.1f}, {st['min']:.1f}–{st['max']:.1f})"
            )

        s_med = s_stat["median"] if s_stat else None
        r_med = r_stat["median"] if r_stat else None
        lines.append(
            f"| {label} | {fmt_cell(s_stat)} | {fmt_cell(r_stat)} | "
            f"{fmt_delta_ms(s_med, r_med)} | {fmt_speedup(s_med, r_med)} |"
        )

    lines.extend(["", "<details>", "<summary>Per-iteration timings & sample systemd-analyze</summary>", ""])
    if systemd_cand.get("systemd_analyze"):
        lines.append(f"- **systemd `systemd-analyze`**: `{systemd_cand['systemd_analyze']}`")
    if rooster_cand.get("systemd_analyze"):
        lines.append(f"- **rooster `systemd-analyze`**: `{rooster_cand['systemd_analyze']}`")
    lines.append("")
    lines.append("| Iter | Candidate | Pre-userspace | Userspace | Kernel-to-finish | Host SSH ready |")
    lines.append("| ---: | --- | ---: | ---: | ---: | ---: |")
    for idx in range(iterations):
        for cand_label, cand in (("systemd", systemd_cand), ("rooster", rooster_cand)):
            r = cand["runs"][idx]
            lines.append(
                f"| {r['iter']} | {cand_label} | {fmt_ms(r['pre_userspace_ms'])} | "
                f"{fmt_ms(r['userspace_ms'])} | {fmt_ms(r['kernel_to_finish_ms'])} | "
                f"{fmt_ms(r['host_ssh_ready_ms'])} |"
            )
    lines.extend(["", "</details>", ""])

    if any(
        c.get("systemd_analyze_critical_chain") or c.get("systemd_analyze_blame")
        for c in (systemd_cand, rooster_cand)
    ):
        lines.extend(
            [
                "<details>",
                "<summary>systemd-analyze critical-chain & blame (first timed run)</summary>",
                "",
            ]
        )
        for cand_label, cand in (("systemd", systemd_cand), ("rooster", rooster_cand)):
            chain = cand.get("systemd_analyze_critical_chain")
            if chain:
                lines.extend([f"### {cand_label} critical-chain", "", "```text", chain, "```", ""])
        for cand_label, cand in (("systemd", systemd_cand), ("rooster", rooster_cand)):
            blame = cand.get("systemd_analyze_blame")
            if blame:
                lines.extend([f"### {cand_label} blame (top 25)", "", "```text", blame, "```", ""])
        lines.extend(["</details>", ""])

    if any(
        c.get("worst_systemd_analyze_critical_chain")
        or c.get("worst_systemd_analyze_blame")
        for c in (systemd_cand, rooster_cand)
    ):
        lines.extend(
            [
                "<details>",
                "<summary>systemd-analyze critical-chain & blame (slowest userspace run)</summary>",
                "",
            ]
        )
        for cand_label, cand in (("systemd", systemd_cand), ("rooster", rooster_cand)):
            worst_iter = cand.get("worst_userspace_iter")
            worst_ms = cand.get("worst_userspace_ms")
            worst_analyze = cand.get("worst_systemd_analyze")
            chain = cand.get("worst_systemd_analyze_critical_chain")
            if chain:
                lines.append(
                    f"### {cand_label} critical-chain (iter {worst_iter}, userspace {fmt_ms(worst_ms)})"
                )
                lines.append("")
                if worst_analyze:
                    lines.append(f"- **systemd-analyze**: `{worst_analyze}`")
                    lines.append("")
                lines.extend(["```text", chain, "```", ""])
        for cand_label, cand in (("systemd", systemd_cand), ("rooster", rooster_cand)):
            worst_iter = cand.get("worst_userspace_iter")
            worst_ms = cand.get("worst_userspace_ms")
            blame = cand.get("worst_systemd_analyze_blame")
            if blame:
                lines.extend(
                    [
                        f"### {cand_label} blame (top 25, iter {worst_iter}, userspace {fmt_ms(worst_ms)})",
                        "",
                        "```text",
                        blame,
                        "```",
                        "",
                    ]
                )
        lines.extend(["</details>", ""])

    if rooster_cand.get("rooster_timings"):
        lines.extend(
            [
                "<details open>",
                "<summary>rooster: timing: breakdown (first timed run)</summary>",
                "",
                "```text",
                rooster_cand["rooster_timings"],
                "```",
                "",
                "</details>",
                "",
            ]
        )

    json_payload: dict[str, Any] = {
        "config": {
            "profile": profile,
            "iterations": iterations,
            "warmup": warmup,
            "cpu_model": cpu_model,
        },
        "candidates": {
            "systemd": {
                "sha": systemd_cand["sha"],
                "image_id": systemd_cand["image_id"],
                "build_duration_s": systemd_cand["build_duration_s"],
                "uki_size_bytes": systemd_cand["uki_size_bytes"],
                "initrd_section_bytes": systemd_cand["initrd_section_bytes"],
                "systemd_analyze": systemd_cand["systemd_analyze"],
                "systemd_analyze_blame": systemd_cand.get("systemd_analyze_blame"),
                "systemd_analyze_critical_chain": systemd_cand.get(
                    "systemd_analyze_critical_chain"
                ),
                "worst_userspace_iter": systemd_cand.get("worst_userspace_iter"),
                "worst_userspace_ms": systemd_cand.get("worst_userspace_ms"),
                "worst_systemd_analyze": systemd_cand.get("worst_systemd_analyze"),
                "worst_systemd_analyze_blame": systemd_cand.get(
                    "worst_systemd_analyze_blame"
                ),
                "worst_systemd_analyze_critical_chain": systemd_cand.get(
                    "worst_systemd_analyze_critical_chain"
                ),
                "summary": summary["systemd"],
                "runs": systemd_cand["runs"],
            },
            "rooster": {
                "sha": rooster_cand["sha"],
                "image_id": rooster_cand["image_id"],
                "build_duration_s": rooster_cand["build_duration_s"],
                "uki_size_bytes": rooster_cand["uki_size_bytes"],
                "initrd_section_bytes": rooster_cand["initrd_section_bytes"],
                "systemd_analyze": rooster_cand["systemd_analyze"],
                "systemd_analyze_blame": rooster_cand.get("systemd_analyze_blame"),
                "systemd_analyze_critical_chain": rooster_cand.get(
                    "systemd_analyze_critical_chain"
                ),
                "worst_userspace_iter": rooster_cand.get("worst_userspace_iter"),
                "worst_userspace_ms": rooster_cand.get("worst_userspace_ms"),
                "worst_systemd_analyze": rooster_cand.get("worst_systemd_analyze"),
                "worst_systemd_analyze_blame": rooster_cand.get(
                    "worst_systemd_analyze_blame"
                ),
                "worst_systemd_analyze_critical_chain": rooster_cand.get(
                    "worst_systemd_analyze_critical_chain"
                ),
                "rooster_timings": rooster_cand.get("rooster_timings"),
                "summary": summary["rooster"],
                "runs": rooster_cand["runs"],
            },
        },
    }
    return "\n".join(lines), json_payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark systemd initrd vs rooster initrd boot speed and size."
    )
    parser.add_argument("--systemd-dir", required=True, type=Path)
    parser.add_argument("--rooster-dir", required=True, type=Path)
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument(
        "--profile", choices=["ssh-var-luks", "none"], default="ssh-var-luks"
    )
    parser.add_argument("--output-md", required=True, type=Path)
    parser.add_argument("--output-json", required=True, type=Path)
    parser.add_argument(
        "--logs-dir", type=Path, default=Path("/tmp/bench-initrd-logs")
    )
    parser.add_argument(
        "--rooster-debug",
        action="store_true",
        default=False,
        help="Pass rooster.debug on the rooster candidate kernel cmdline and capture rooster: timing: lines from dmesg",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.iterations < 1:
        print("ERROR: --iterations must be >= 1", file=sys.stderr)
        return 1
    if args.warmup < 0:
        print("ERROR: --warmup must be >= 0", file=sys.stderr)
        return 1

    systemd_dir = args.systemd_dir.resolve()
    rooster_dir = args.rooster_dir.resolve()

    if not (systemd_dir / "mkosi.images/initrd/mkosi.conf").is_file():
        print(
            f"ERROR: {systemd_dir}/mkosi.images/initrd/mkosi.conf not found. "
            "Pass a systemd_ref commit/tag that still uses the systemd initrd.",
            file=sys.stderr,
        )
        return 1
    if not (rooster_dir / "mkosi.finalize-rooster").is_file():
        print(
            f"ERROR: {rooster_dir}/mkosi.finalize-rooster not found. "
            "Pass a rooster_ref commit/branch that uses rooster initrd.",
            file=sys.stderr,
        )
        return 1

    args.logs_dir.mkdir(parents=True, exist_ok=True)
    ssh_pub_key = generate_shared_ssh_key()

    work_dir = Path(tempfile.mkdtemp(prefix="bench-initrd-work-"))
    try:
        systemd_cand = prepare_candidate(
            "systemd", systemd_dir, work_dir, ssh_pub_key, args.profile
        )
        rooster_cand = prepare_candidate(
            "rooster",
            rooster_dir,
            work_dir,
            ssh_pub_key,
            args.profile,
            rooster_debug=args.rooster_debug,
        )

        total_runs = args.warmup + args.iterations
        for run_idx in range(total_runs):
            order = (
                [systemd_cand, rooster_cand]
                if run_idx % 2 == 0
                else [rooster_cand, systemd_cand]
            )
            phase = "warmup" if run_idx < args.warmup else "timed"
            for cand in order:
                print(
                    f"\n--- Booting {cand['name']} (run {run_idx + 1}/{total_runs}, {phase}) ---",
                    flush=True,
                )
                metrics = run_single_boot(
                    cand,
                    run_idx,
                    args.profile,
                    args.logs_dir,
                    work_dir,
                    is_warmup=(run_idx < args.warmup),
                )
                print(
                    f"[{cand['name']} run {run_idx + 1}] pre_userspace={fmt_ms(metrics['pre_userspace_ms'])} "
                    f"userspace={fmt_ms(metrics['userspace_ms'])} "
                    f"total={fmt_ms(metrics['kernel_to_finish_ms'])} "
                    f"ssh_ready={fmt_ms(metrics['host_ssh_ready_ms'])}",
                    flush=True,
                )
                if run_idx >= args.warmup:
                    cand["runs"].append(metrics)

        report_md, report_json = build_report(
            systemd_cand, rooster_cand, args.profile, args.iterations, args.warmup
        )
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(report_md, encoding="utf-8")
        args.output_json.write_text(
            json.dumps(report_json, indent=2) + "\n", encoding="utf-8"
        )
        print("\n" + report_md, flush=True)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
