// SPDX-License-Identifier: MIT OR Apache-2.0
// Appended to a temporary copy of rustc_monomorphize's crate root.
extern crate tikv_jemalloc_sys as _;
mod overlap;

struct Callbacks(usize);

impl rustc_driver::Callbacks for Callbacks {
    fn config(&mut self, cfg: &mut rustc_interface::interface::Config) {
        #[cfg(rust100)]
        {
            cfg.opts.jobs.frontend = std::num::NonZero::new(self.0);
        }
        #[cfg(not(rust100))]
        {
            cfg.opts.unstable_opts.threads = self.0;
        }
        assert!(cfg.override_queries.is_none());
        cfg.override_queries = Some(|_, providers| {
            providers.queries.collect_and_partition_mono_items =
                partitioning::collect_and_partition_mono_items;
        });
    }
}

fn main() -> std::process::ExitCode {
    let threads = std::env::var("RUNSKI_RUST_THREADS")
        .ok()
        .and_then(|v| v.parse::<usize>().ok())
        .unwrap_or(0);
    if threads == 0 || threads > std::thread::available_parallelism().map_or(1, |n| n.get()) {
        eprintln!("RUNSKI_RUST_THREADS must be between 1 and the number of available CPUs");
        return std::process::ExitCode::FAILURE;
    }
    if std::env::var_os("RUSTC_BOOTSTRAP").is_some() {
        eprintln!("Remove RUSTC_BOOTSTRAP before running the driver");
        return std::process::ExitCode::FAILURE;
    }
    let args: Vec<_> = std::env::args().collect();
    rustc_driver::catch_with_exit_code(|| {
        rustc_driver::run_compiler(&args, &mut Callbacks(threads))
    })
}
