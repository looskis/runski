import Darwin
import Foundation
#if arch(arm64)
import Virtualization
#endif

/// One disposable Linux registration. The host never accepts a Linux job itself.
public struct LinuxWorker: Sendable {
    let arguments: [String]
    let rosetta: Bool
    let prepared: Bool
    let warmDisk: Int

    public init(url: String, name: String, labels: String, cpus: Int, memory: Int, disk: Int,
                profile: String, lifetime: Int, cache: String, operatorHome: URL? = nil,
                rosetta: Bool = false, prepared: Bool = false, warmDisk: Int = 0) throws {
        guard url.range(of: #"\Ahttps://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+\z"#,
                        options: .regularExpression) != nil,
              ![".", ".."].contains(String(url.split(separator: "/").last ?? "")) else {
            throw WorkerError("Expected https://github.com/owner/repository")
        }
        guard name.range(of: #"\A[A-Za-z0-9][A-Za-z0-9._-]{0,62}\z"#, options: .regularExpression) != nil else {
            throw WorkerError("Use a unique runner name of 1–63 characters.")
        }
        var tags = ["runski-linux", "runski-linux-arm64"]
        // Web guests have the Rust tools, but belong to a separate scheduling pool.
        if profile == "rust" || profile == "web" { tags.append("runski-\(profile)") }
        if rosetta { tags.append("runski-rosetta") }
        for label in labels.split(separator: ",") {
            let tag = String(label)
            guard tag.range(of: #"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\z"#, options: .regularExpression) != nil,
                  !["macos", "windows", "x64", "x86", "arm", "runski-macos-arm64", "runski-rust",
                    "runski-web", "runski-rosetta", "self-hosted", "linux", "arm64"].contains(tag.lowercased()) else {
                throw WorkerError("Invalid or reserved Linux runner label.")
            }
            if !tags.contains(where: { $0.lowercased() == tag.lowercased() }) { tags.append(tag) }
        }
        guard (2...128).contains(cpus), (4...1024).contains(memory), (20...2048).contains(disk),
              (10...1440).contains(lifetime), ["base", "rust", "web"].contains(profile),
              cache.hasPrefix("/"), !cache.contains("\n") else {
            throw WorkerError("Invalid resource limit, lifetime, profile or cache directory.")
        }
        // Cache disks belong to a pool. Its name is the part before the guest's random suffix.
        guard warmDisk == 0 || (prepared && (20...2048).contains(warmDisk) && Self.pool(name) != nil) else {
            throw WorkerError("A warm disk of 20–2048 GiB requires --prepared and a pool runner name.")
        }
        var args = [url, name, tags.joined(separator: ","), String(cpus), String(memory),
                    String(disk), profile, String(lifetime), cache]
        if profile == "rust", let home = operatorHome, let pool = Self.pool(name),
           let pin = try Self.toolchain(in: home, pool: pool) {
            args.append(pin)
        }
        self.rosetta = rosetta
        self.prepared = prepared
        self.warmDisk = warmDisk
        arguments = args
    }

    private static func pool(_ name: String) -> String? {
        name.range(of: #"\A[a-z0-9][a-z0-9-]{0,23}\.[a-f0-9]{20}\z"#, options: .regularExpression) == nil
            ? nil : String(name.prefix { $0 != "." })
    }

    /// Read an optional operator pin outside the checkout. Resolve every path
    /// component against its open parent, refusing links and shared writers.
    private static func toolchain(in home: URL, pool: String) throws -> String? {
        let unsafe = WorkerError("Use a private operator-owned prewarm directory and toolchain file.")
        let flags = O_RDONLY | O_NOFOLLOW | O_CLOEXEC
        var parent = open(home.path, flags | O_DIRECTORY)
        guard parent >= 0 else { throw unsafe }
        defer { close(parent) }
        var info = stat()
        guard fstat(parent, &info) == 0, info.st_uid == getuid(), info.st_mode & 0o022 == 0 else {
            throw unsafe
        }
        for part in [".local", "share", "runski", "prewarm", pool + ".rust-toolchain"] {
            let file = part.hasSuffix(".rust-toolchain")
            let next = openat(parent, part, flags | (file ? O_NONBLOCK : O_DIRECTORY))
            if next < 0 {
                if errno == ENOENT { return nil }
                throw unsafe
            }
            close(parent)
            parent = next
            guard fstat(parent, &info) == 0, info.st_uid == getuid(),
                  info.st_mode & ((file || part == "prewarm") ? 0o077 : 0o022) == 0 else {
                throw unsafe
            }
        }
        guard info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
              (1...32).contains(info.st_size) else { throw unsafe }
        var bytes = [UInt8](repeating: 0, count: 33)
        let count = bytes.withUnsafeMutableBytes { read(parent, $0.baseAddress, $0.count) }
        guard count == info.st_size else { throw unsafe }
        let version = String(decoding: bytes.prefix(count), as: UTF8.self)
        guard version.range(of: #"\A[1-9][0-9]{0,3}(?:\.(?:0|[1-9][0-9]{0,3})){2}\n?\z"#,
                            options: .regularExpression) != nil else {
            throw WorkerError("Expected a single stable Rust version such as 1.100.0.")
        }
        return String(version.prefix { $0 != "\n" })
    }

    /// Environment for the supervisor. It inherits nothing else from the operator.
    func environment(prepareOnly: Bool) -> [String] {
        ["PATH=/usr/bin:/bin:/usr/sbin:/sbin", "USER=" + NSUserName(), "LANG=en_US.UTF-8",
         "RUNSKI_ROSETTA=" + (rosetta ? "1" : "0"),
         "RUNSKI_MODE=" + (prepareOnly ? "prepare" : prepared ? "reuse" : "worker"),
         "RUNSKI_WARM_DISK=" + String(warmDisk)]
    }

    /// `prepareOnly` refreshes the private disk that prepared guests start from.
    /// It needs no registration token and never runs a job.
    public func run(prepareOnly: Bool = false) throws -> Never {
        #if arch(arm64)
        guard prepareOnly || isatty(STDIN_FILENO) == 0 else {
            throw WorkerError("Pipe a repository registration token to stdin.")
        }
        guard getuid() != 0 else { throw WorkerError("Run the VM as a non-root operator.") }
        // Never prompt or install software from an unattended worker.
        if rosetta && VZLinuxRosettaDirectoryShare.availability != .installed {
            throw WorkerError("Rosetta for Linux is not installed. Omit --rosetta on this host.")
        }
        // A foreground supervisor owns cleanup even when the coordinator disconnects.
        let command = ["/usr/bin/env", "-i"] + environment(prepareOnly: prepareOnly)
            + ["/bin/bash", "-c", Self.supervisor, "runski-linux"] + arguments
        var argv = command.map { strdup($0) } + [nil]
        defer { argv.forEach { free($0) } }
        guard !argv.dropLast().contains(nil) else { throw WorkerError("Could not allocate VM arguments.") }
        // Swift can run a command on a worker thread, which blocks signals. The supervisor
        // would inherit that and ignore every request to stop until its guest has booted.
        var none = sigset_t()
        sigemptyset(&none)
        pthread_sigmask(SIG_SETMASK, &none, nil)
        execv("/usr/bin/env", &argv)
        throw WorkerError("Failed to start the VM supervisor.")
        #else
        throw WorkerError("Linux VMs currently require an Apple Silicon host.")
        #endif
    }
}
