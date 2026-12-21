import ArgumentParser
import Foundation
import RunskiCore

extension Runski {
    struct Linux: ParsableCommand {
        static let configuration = CommandConfiguration(
            abstract: "Provision an isolated Ubuntu ARM64 VM, run one GitHub Actions job and remove it.")
        @Option(help: "GitHub.com repository URL. Pipe its registration token on stdin.") var url: String
        @Option(help: "Unique registration name.") var name: String
        @Option(help: "Comma-separated extra labels.") var labels = ""
        @Option(help: "Virtual CPUs per guest.") var cpus = 4
        @Option(help: "RAM per guest in GiB.") var memory = 8
        @Option(help: "Sparse guest disk limit in GiB.") var disk = 60
        @Option(help: "Guest toolset, base, rust or web.") var profile = "base"
        @Flag(help: "Use the Mac's installed Rosetta for x86_64 Linux executables.") var rosetta = false
        @Option(help: "Maximum minutes after provisioning, including queue and execution.") var lifetime = 120
        @Option(help: "Operator-owned cache for verified downloads and prepared disks.") var cache: String?
        @Flag(help: "Start from a private prepared disk. Build it when it is missing or a week old.") var prepared = false
        @Flag(help: "Refresh that disk without a registration token or job, then exit.") var prepareOnly = false
        @Option(help: "Attach a copy of the pool's cache disk with this limit in GiB. Requires --prepared.") var warmDisk = 0

        func run() throws {
            let home = FileManager.default.homeDirectoryForCurrentUser
            try LinuxWorker(url: url, name: name, labels: labels, cpus: cpus, memory: memory, disk: disk,
                            profile: profile, lifetime: lifetime,
                            cache: cache ?? home.appendingPathComponent("Library/Caches/dev.runski/linux").path,
                            operatorHome: home, rosetta: rosetta, prepared: prepared || prepareOnly,
                            warmDisk: warmDisk).run(prepareOnly: prepareOnly)
        }
    }
}
