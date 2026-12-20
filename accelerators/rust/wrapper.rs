// SPDX-License-Identifier: MIT OR Apache-2.0
//! Cargo passes the original compiler as argv[1]. Preserve non-UTF-8 arguments.
use std::env;
use std::ffi::{OsStr, OsString};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};

const ROOT: &str = env!("RUNSKI_BUILT_SYSROOT");
const HOST: &str = env!("RUNSKI_BUILT_HOST");

fn value<'a>(args: &'a [OsString], name: &str) -> Option<&'a OsStr> {
    args.iter().enumerate().find_map(|(i, arg)| {
        if arg == name {
            return args.get(i + 1).map(OsString::as_os_str);
        }
        arg.to_str()?
            .strip_prefix(name)?
            .strip_prefix('=')
            .map(OsStr::new)
    })
}

fn codegen(args: &[OsString], name: &str) -> bool {
    args.iter().enumerate().any(|(i, arg)| {
        let setting = if arg == "-C" || arg == "--codegen" {
            args.get(i + 1).and_then(|s| s.to_str())
        } else {
            arg.to_str().and_then(|s| {
                s.strip_prefix("-C")
                    .or_else(|| s.strip_prefix("--codegen="))
            })
        };
        setting.is_some_and(|s| s.split('=').next() == Some(name))
    })
}

fn debug_dir(dir: &OsStr) -> bool {
    // Cargo 1.95 shares debug/deps. Cargo 1.100 gives each compilation a
    // debug/build/<package>/<hash>/out directory. Anchor both at the leaf so
    // "debug" anywhere in the user's workspace cannot enable release tuning.
    let dir = Path::new(dir);
    dir.ends_with("debug/deps")
        || (dir.ends_with("out")
            && dir
                .ancestors()
                .nth(3)
                .is_some_and(|path| path.ends_with("debug/build")))
}

fn debug_compile(args: &[OsString]) -> bool {
    value(args, "--out-dir").is_some_and(debug_dir)
        && value(args, "--crate-name").is_some()
        && value(args, "--target").is_none_or(|target| target == HOST)
        && value(args, "--sysroot").is_none()
        && !args
            .iter()
            .any(|arg| arg == "--print" || arg.to_string_lossy().starts_with("--print="))
        && value(args, "--emit")
            .is_some_and(|emit| emit.to_string_lossy().split(',').any(|s| s == "link"))
}

enum Driver {
    Primary,
    Test(OsString),
}

fn selected(args: &[OsString]) -> Option<Driver> {
    let package = env::var("RUNSKI_RUST_PACKAGE").ok()?;
    if package.is_empty()
        || env::var("CARGO_PKG_NAME").as_ref() != Ok(&package)
        || value(args, "--crate-type") == Some(OsStr::new("proc-macro"))
        || codegen(args, "incremental")
    {
        return None;
    }
    let name = value(args, "--crate-name")?;
    let primary = env::var("RUNSKI_RUST_CRATE").unwrap_or_else(|_| package.replace('-', "_"));
    if name == OsStr::new(&primary) {
        return Some(Driver::Primary);
    }
    if args.iter().any(|arg| arg == "--test")
        && env::var("RUNSKI_RUST_TEST_CRATES")
            .ok()?
            .split_ascii_whitespace()
            .any(|candidate| name == OsStr::new(candidate))
    {
        return Some(Driver::Test(env::var_os("RUNSKI_RUST_TEST_THREADS")?));
    }
    None
}

fn linker(args: &[OsString]) -> Result<Command, String> {
    let mac = cfg!(target_os = "macos");
    let name = if mac { "ld64.lld" } else { "ld.lld" };
    let binary = if let Some(path) = env::var_os("RUNSKI_RUST_LLD_PATH") {
        PathBuf::from(path)
    } else if !mac && Path::new("/usr/bin/ld.lld").is_file() {
        PathBuf::from("/usr/bin/ld.lld")
    } else {
        Path::new(ROOT)
            .join("lib/rustlib")
            .join(HOST)
            .join("bin/gcc-ld")
            .join(name)
    };
    if !binary.is_absolute() || !binary.is_file() {
        return Err(format!(
            "set RUNSKI_RUST_LLD_PATH to an absolute path to {name}"
        ));
    }
    let mut cmd = Command::new("/usr/bin/clang");
    let mut lld = OsString::from("-fuse-ld=");
    lld.push(binary);
    if mac {
        cmd.arg("-mlinker-version=900");
    } else {
        cmd.arg("-Wl,--threads=2");
    }
    cmd.arg(lld).args(args);
    Ok(cmd)
}

fn compiler(args: &[OsString]) -> Result<Command, String> {
    let (compiler, args) = args
        .split_first()
        .ok_or("expected compiler as first argument")?;
    let mut stock = Command::new(compiler);
    stock.args(args);
    if Path::new(compiler).file_name() != Some(OsStr::new("rustc")) || !debug_compile(args) {
        return Ok(stock);
    }
    let this = env::current_exe().map_err(|e| e.to_string())?;
    let mut cmd = if let Some(selection) = selected(args) {
        // Reject a different toolchain even when the user invoked a rustup proxy.
        let output = Command::new(compiler)
            .args(["--print", "sysroot"])
            .output()
            .map_err(|e| e.to_string())?;
        if !output.status.success() || String::from_utf8_lossy(&output.stdout).trim() != ROOT {
            return Err("compiler sysroot mismatch, rebuild with the selected toolchain".into());
        }
        let mut driver = Command::new(this.with_file_name("rustc-driver"));
        driver.args(["--sysroot", ROOT]).args(args);
        if let Driver::Test(threads) = selection {
            driver.env("RUNSKI_RUST_THREADS", threads);
        }
        if env::var_os("RUNSKI_RUST_TRACE").is_some() {
            eprintln!(
                "Runski Rust driver selected for {} ({})",
                env::var("CARGO_PKG_NAME").unwrap(),
                value(args, "--crate-name").unwrap().to_string_lossy()
            );
        }
        driver
    } else {
        stock
    };
    if env::var("RUNSKI_RUST_LLD").as_deref() == Ok("1") && !codegen(args, "linker") {
        let mut arg = OsString::from("-Clinker=");
        arg.push(this.with_file_name("runski-cc"));
        cmd.arg(arg);
    }
    Ok(cmd)
}

fn main() -> ExitCode {
    let mut args = env::args_os();
    let this = args.next().unwrap();
    let rest: Vec<_> = args.collect();
    let command = if Path::new(&this).file_name() == Some(OsStr::new("runski-cc")) {
        linker(&rest)
    } else {
        compiler(&rest)
    };
    match command {
        Ok(mut cmd) => eprintln!("Runski launch failed: {}", cmd.exec()),
        Err(message) => eprintln!("Runski Rust: {message}"),
    }
    ExitCode::FAILURE
}
