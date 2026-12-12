use std::env;
use std::ffi::CString;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::os::raw::{c_char, c_int, c_ulong, c_void};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{self, Command};

const MS_BIND: c_ulong = 4096;

extern "C" {
    fn mount(
        source: *const c_char,
        target: *const c_char,
        filesystemtype: *const c_char,
        mountflags: c_ulong,
        data: *const c_void,
    ) -> c_int;
    fn chroot(path: *const c_char) -> c_int;
    fn chdir(path: *const c_char) -> c_int;
}

fn to_cstring(s: &str) -> io::Result<CString> {
    CString::new(s).map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "interior NUL byte"))
}

fn c_mount(
    source: &str,
    target: &str,
    fstype: Option<&str>,
    flags: c_ulong,
    data: Option<&str>,
) -> io::Result<()> {
    let c_src = to_cstring(source)?;
    let c_tgt = to_cstring(target)?;
    let c_fs = fstype.map(to_cstring).transpose()?;
    let c_data = data.map(to_cstring).transpose()?;

    let rc = unsafe {
        mount(
            c_src.as_ptr(),
            c_tgt.as_ptr(),
            c_fs.as_ref().map_or(std::ptr::null(), |s| s.as_ptr()),
            flags,
            c_data
                .as_ref()
                .map_or(std::ptr::null(), |s| s.as_ptr().cast::<c_void>()),
        )
    };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn is_mountpoint(parent: &Path, child: &Path) -> bool {
    match (fs::metadata(parent), fs::metadata(child)) {
        (Ok(p), Ok(c)) => p.dev() != c.dev(),
        _ => false,
    }
}

fn run_setfiles_in_chroot(newroot: &Path, args: &[&str]) -> io::Result<bool> {
    let c_newroot = to_cstring(&newroot.to_string_lossy())?;
    let mut cmd = Command::new("/usr/sbin/setfiles");
    cmd.args(args);
    // Safety: chroot + chdir("/") use pre-allocated C strings and async-signal-safe syscalls.
    unsafe {
        cmd.pre_exec(move || {
            if chroot(c_newroot.as_ptr()) != 0 {
                return Err(io::Error::last_os_error());
            }
            if chdir(b"/\0".as_ptr().cast::<c_char>()) != 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    Ok(cmd.status()?.success())
}

fn write_machine_id(machine_id_path: &Path) -> io::Result<()> {
    let raw = match fs::read_to_string("/proc/sys/kernel/random/uuid") {
        Ok(s) => s,
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::PermissionDenied
            ) =>
        {
            return Ok(());
        }
        Err(e) => return Err(e),
    };

    let stripped: String = raw.chars().filter(|&ch| ch != '-').collect();
    let mut file = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .open(machine_id_path)?;
    file.write_all(stripped.as_bytes())?;
    fs::set_permissions(machine_id_path, fs::Permissions::from_mode(0o444))?;
    Ok(())
}

fn run() -> io::Result<()> {
    let newroot_str = env::args()
        .nth(1)
        .filter(|s| !s.is_empty())
        .or_else(|| env::var("ROOSTER_NEWROOT").ok().filter(|s| !s.is_empty()))
        .or_else(|| env::var("SYSROOT").ok().filter(|s| !s.is_empty()))
        .unwrap_or_else(|| "/newroot".to_string());
    let newroot = PathBuf::from(&newroot_str);

    let var_dir = newroot.join("var");
    let var_mounted = is_mountpoint(&newroot, &var_dir);
    let machine_id_var = var_dir.join("lib/iota/machine-id");
    let credstore_var = var_dir.join("lib/credstore.encrypted");

    if var_mounted {
        let iota_dir = var_dir.join("lib/iota");
        let site_gens_dir = iota_dir.join("site/gens");
        let ssh_dir = var_dir.join("lib/ssh");

        fs::create_dir_all(&site_gens_dir)?;
        fs::create_dir_all(&credstore_var)?;
        fs::create_dir_all(&ssh_dir)?;
        fs::set_permissions(&credstore_var, fs::Permissions::from_mode(0o700))?;
        fs::set_permissions(&ssh_dir, fs::Permissions::from_mode(0o700))?;

        if fs::metadata(&machine_id_var).map_or(true, |m| m.len() == 0) {
            write_machine_id(&machine_id_var)?;
        }

        let setfiles_path = newroot.join("usr/sbin/setfiles");
        let file_contexts_path = newroot.join("etc/selinux/targeted/contexts/files/file_contexts");
        let setfiles_executable = fs::metadata(&setfiles_path)
            .is_ok_and(|m| m.is_file() && (m.permissions().mode() & 0o111) != 0);

        if setfiles_executable && file_contexts_path.is_file() {
            let labeled_marker = var_dir.join(".selinux-labeled");
            if fs::symlink_metadata(&labeled_marker).is_err() {
                OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(true)
                    .open(&labeled_marker)?;
                let ok = run_setfiles_in_chroot(
                    &newroot,
                    &[
                        "-m",
                        "-F",
                        "/etc/selinux/targeted/contexts/files/file_contexts",
                        "/var",
                    ],
                )
                .unwrap_or(false);
                if !ok {
                    let _ = fs::remove_file(&labeled_marker);
                    return Err(io::Error::other("setfiles /var failed"));
                }
            } else {
                let _ = run_setfiles_in_chroot(
                    &newroot,
                    &[
                        "-m",
                        "-F",
                        "/etc/selinux/targeted/contexts/files/file_contexts",
                        "/var/lib/iota",
                        "/var/lib/credstore.encrypted",
                        "/var/lib/ssh",
                    ],
                );
                if var_dir.join("roothome/.ssh").is_dir() {
                    let _ = run_setfiles_in_chroot(
                        &newroot,
                        &[
                            "-m",
                            "-F",
                            "/etc/selinux/targeted/contexts/files/file_contexts",
                            "/var/roothome/.ssh",
                        ],
                    );
                }
            }
        }
    }

    fs::create_dir_all("/run/.etc-overlay")?;
    c_mount(
        "tmpfs",
        "/run/.etc-overlay",
        Some("tmpfs"),
        0,
        Some("mode=0755,size=64m"),
    )?;
    fs::create_dir_all("/run/.etc-overlay/upper")?;
    fs::create_dir_all("/run/.etc-overlay/work")?;

    let etc_path = newroot.join("etc");
    let overlay_opts = format!(
        "lowerdir={},upperdir=/run/.etc-overlay/upper,workdir=/run/.etc-overlay/work",
        etc_path.display()
    );
    c_mount(
        "overlay",
        &etc_path.to_string_lossy(),
        Some("overlay"),
        0,
        Some(&overlay_opts),
    )?;

    if var_mounted {
        let credstore_etc = etc_path.join("credstore.encrypted");
        fs::create_dir_all(&credstore_etc)?;
        c_mount(
            &credstore_var.to_string_lossy(),
            &credstore_etc.to_string_lossy(),
            None,
            MS_BIND,
            None,
        )?;

        if fs::metadata(&machine_id_var).is_ok_and(|m| m.len() > 0) {
            let machine_id_etc = etc_path.join("machine-id");
            if fs::symlink_metadata(&machine_id_etc).is_err() {
                OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(false)
                    .open(&machine_id_etc)?;
            }
            c_mount(
                &machine_id_var.to_string_lossy(),
                &machine_id_etc.to_string_lossy(),
                None,
                MS_BIND,
                None,
            )?;
        }
    }

    Ok(())
}

fn main() {
    if let Err(err) = run() {
        eprintln!("mount-etc-overlay: {err}");
        process::exit(1);
    }
}
