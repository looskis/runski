import CryptoKit
import Darwin
import Foundation

/// Runner-owned defaults for trusted branch jobs. Plans and checkouts cannot
/// supply a profile path or an arbitrary environment dictionary.
struct JobProfile {
    private struct File: Decodable {
        let version: Int
        let rules: [Rule]
    }

    private struct Rule: Decodable {
        let repository: String
        let ref: String
        let workflow: String
        let job: String
        let cargoJobs: Int?
        let testThreads: Int?
        let incremental: Bool?
        let devDebug: Int?
        let testDebug: Int?
        let cache: Bool?
        let compilerHook: String?

        var scope: [String] { [repository, ref, workflow, job] }

        func validate() throws {
            let repo = repository.split(separator: "/", omittingEmptySubsequences: false)
            guard repo.count == 2, repo.allSatisfy({ !$0.isEmpty }),
                  ref.hasPrefix("refs/heads/"), ref.count > "refs/heads/".count,
                  workflow.hasPrefix(".github/workflows/"),
                  workflow.hasSuffix(".yml") || workflow.hasSuffix(".yaml"),
                  !workflow.contains(".."), !job.isEmpty,
                  scope.allSatisfy({ !$0.contains("*") && !$0.utf8.contains(0) }),
                  [cargoJobs, testThreads].compactMap({ $0 }).allSatisfy({ (1...1024).contains($0) }),
                  [devDebug, testDebug].compactMap({ $0 }).allSatisfy({ (0...2).contains($0) }) else {
                throw WorkerError("Invalid runner profile selector or Rust settings.")
            }
        }
    }

    let defaults: [String: String]
    let compilerHook: String?

    private static func read(_ url: URL) throws -> File? {
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        if fd == -1 && errno == ENOENT { return nil }
        guard fd >= 0 else { throw WorkerError("Cannot open the runner profile.") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              [getuid(), 0].contains(info.st_uid), info.st_mode & 0o077 == 0,
              info.st_size > 0, info.st_size <= 65536 else {
            throw WorkerError("Expected a private runner-owned profile file (mode 0600, maximum 64 KiB).")
        }
        guard let bytes = try? handle.read(upToCount: 65537), bytes.count == info.st_size,
              let file = try? JSONDecoder().decode(File.self, from: bytes), file.version == 1 else {
            throw WorkerError("Invalid runner profile. Expected version 1 JSON.")
        }
        var seen = Set<[String]>()
        for rule in file.rules {
            try rule.validate()
            guard seen.insert(rule.scope).inserted else { throw WorkerError("Duplicate runner profile selector.") }
        }
        return file
    }

    private static func privateDirectory(_ url: URL) throws {
        if mkdir(url.path, 0o700) != 0 && errno != EEXIST {
            throw WorkerError("Cannot create the runner target cache.")
        }
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR,
              info.st_uid == getuid(), info.st_mode & 0o077 == 0 else {
            throw WorkerError("Expected a private runner-owned target cache directory.")
        }
    }

    static func load(paths: Paths, message: AgentJobRequestMessage) throws -> JobProfile? {
        guard let github = message.context("github"),
              let event = github["event_name"]?.stringValue, ["push", "workflow_dispatch"].contains(event),
              let repository = github["repository"]?.stringValue,
              let ref = github["ref"]?.stringValue, ref.hasPrefix("refs/heads/"),
              let job = message.variable("system.github.job") ?? github["job"]?.stringValue ?? message.jobName,
              let file = try read(paths.home.appendingPathComponent("profile.json")) else { return nil }
        let workflowRef: String
        if let full = github["workflow_ref"]?.stringValue {
            workflowRef = full
        } else if let path = message.variable("system.workflowFileFullPath"),
                  message.variable("system.workflowFileRef") == ref {
            workflowRef = "\(repository)/\(path)@\(ref)"
        } else { return nil }
        guard let rule = file.rules.first(where: {
            $0.repository == repository && $0.ref == ref && $0.job == job &&
            workflowRef == "\(repository)/\($0.workflow)@\(ref)"
        }) else { return nil }

        var env = [String: String]()
        if let jobs = rule.cargoJobs { env["CARGO_BUILD_JOBS"] = String(jobs) }
        if let threads = rule.testThreads { env["RUST_TEST_THREADS"] = String(threads) }
        if let flag = rule.incremental {
            env["CARGO_PROFILE_DEV_INCREMENTAL"] = String(flag)
            env["CARGO_PROFILE_TEST_INCREMENTAL"] = String(flag)
        }
        if let debug = rule.devDebug { env["CARGO_PROFILE_DEV_DEBUG"] = String(debug) }
        if let debug = rule.testDebug { env["CARGO_PROFILE_TEST_DEBUG"] = String(debug) }
        if let hook = rule.compilerHook {
            var info = stat()
            let file = URL(fileURLWithPath: hook)
            let resolved = file.resolvingSymlinksInPath().path
            let work = paths.workDir.resolvingSymlinksInPath().path
            guard hook.hasPrefix("/"), !hook.utf8.contains(0),
                  !resolved.hasPrefix(work + "/"), lstat(hook, &info) == 0,
                  info.st_mode & S_IFMT == S_IFREG, [getuid(), 0].contains(info.st_uid),
                  info.st_mode & 0o022 == 0, access(hook, X_OK) == 0 else {
                throw WorkerError("Invalid runner compiler hook. Use a trusted absolute executable outside the workspace.")
            }
        }
        if rule.cache == true {
            let root = paths.home.appendingPathComponent("cargo-targets")
            let server = github["server_url"]?.stringValue ?? "https://github.com"
            let scope = rule.scope + [server, event, Platform.archLabel, rule.compilerHook ?? ""]
            let digest = SHA256.hash(data: try JSONEncoder().encode(scope)).map { String(format: "%02x", $0) }.joined()
            let target = root.appendingPathComponent(digest)
            try privateDirectory(root)
            try privateDirectory(target)
            env["CARGO_TARGET_DIR"] = target.path
        }
        return JobProfile(defaults: env, compilerHook: rule.compilerHook)
    }

    /// Never put the hook in a job-wide environment. Only accept a single
    /// literal command with known debug/test options and no shell constructs.
    func applyHook(to env: inout [String: String], script: String, shell: String?) {
        guard let hook = compilerHook, ["bash", "sh", "zsh"].contains(shell ?? "bash"),
              env["RUSTC_WRAPPER"] == nil, env["RUSTC_WORKSPACE_WRAPPER"] == nil,
              env["CARGO_BUILD_RUSTC_WRAPPER"] == nil, env["CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER"] == nil else { return }
        let words = script.trimmingCharacters(in: .whitespacesAndNewlines).split { $0 == " " || $0 == "\t" }
        let flags: Set<Substring> = ["--workspace", "--locked", "--frozen", "--offline", "--all-targets",
                                     "--all-features", "--no-default-features", "--no-run", "--lib",
                                     "--bins", "--tests", "--examples", "--doc", "--quiet", "--verbose"]
        guard words.count >= 2, words[0] == "cargo", ["build", "check", "test"].contains(words[1]),
              words.dropFirst(2).allSatisfy({ flags.contains($0) }) else { return }
        env["RUSTC_WORKSPACE_WRAPPER"] = hook
    }
}
