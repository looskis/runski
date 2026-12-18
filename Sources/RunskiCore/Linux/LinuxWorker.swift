import Darwin
import Foundation

/// One disposable Linux registration. The host never accepts a Linux job itself.
public struct LinuxWorker: Sendable {
    let arguments: [String]

    public init(url: String, name: String, labels: String, cpus: Int, memory: Int, disk: Int,
                profile: String, lifetime: Int, cache: String) throws {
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
        for label in labels.split(separator: ",") {
            let tag = String(label)
            guard tag.range(of: #"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\z"#, options: .regularExpression) != nil,
                  !["macos", "windows", "x64", "x86", "arm", "runski-macos-arm64", "runski-rust",
                    "runski-web", "self-hosted", "linux", "arm64"].contains(tag.lowercased()) else {
                throw WorkerError("Invalid or reserved Linux runner label.")
            }
            if !tags.contains(where: { $0.lowercased() == tag.lowercased() }) { tags.append(tag) }
        }
        guard (2...128).contains(cpus), (4...1024).contains(memory), (20...2048).contains(disk),
              (10...1440).contains(lifetime), ["base", "rust", "web"].contains(profile),
              cache.hasPrefix("/"), !cache.contains("\n") else {
            throw WorkerError("Invalid resource limit, lifetime, profile or cache directory.")
        }
        arguments = [url, name, tags.joined(separator: ","), String(cpus), String(memory),
                     String(disk), profile, String(lifetime), cache]
    }

    public func run() throws -> Never {
        #if arch(arm64)
        guard isatty(STDIN_FILENO) == 0 else { throw WorkerError("Pipe a repository registration token to stdin.") }
        guard getuid() != 0 else { throw WorkerError("Run the VM as a non-root operator.") }
        // A foreground supervisor owns cleanup even when the coordinator disconnects.
        let command = ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "USER=" + NSUserName(),
                       "LANG=en_US.UTF-8", "/bin/bash", "-c", Self.supervisor, "runski-linux"] + arguments
        var argv = command.map { strdup($0) } + [nil]
        defer { argv.forEach { free($0) } }
        guard !argv.dropLast().contains(nil) else { throw WorkerError("Could not allocate VM arguments.") }
        execv("/usr/bin/env", &argv)
        throw WorkerError("Failed to start the VM supervisor.")
        #else
        throw WorkerError("Linux VMs currently require an Apple Silicon host.")
        #endif
    }
}
