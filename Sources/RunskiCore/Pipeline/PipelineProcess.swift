import Darwin
import Foundation

/// Direct file redirection avoids unbounded output buffers. Each task owns a process
/// group so interruption reaches the tools launched by the task's shell as well.
enum PipelineProcess {
    static func run(_ command: [String], env: [String: String], log: URL) async throws -> Int32 {
        try Task.checkCancellation()
        let pid = try spawn(command, env: env, log: log)
        do {
            while true {
                var info = siginfo_t()
                if waitid(P_PID, id_t(pid), &info, WEXITED | WNOHANG) == -1 {
                    if errno == EINTR { continue }
                    throw WorkerError("Could not collect pipeline child status (errno \(errno)).")
                }
                if info.si_pid != 0 {
                    return info.si_code == CLD_EXITED ? info.si_status : 128 + info.si_status
                }
                try await Task.sleep(for: .milliseconds(20))
            }
        } catch is CancellationError {
            // Leave the leader unreaped until escalation to avoid signalling a recycled PID.
            kill(-pid, SIGTERM)
            await Task.detached { try? await Task.sleep(for: .seconds(1)) }.value
            kill(-pid, SIGKILL)
            while waitpid(pid, nil, 0) == -1 && errno == EINTR {}
            throw CancellationError()
        }
    }

    private static func spawn(_ command: [String], env: [String: String], log: URL) throws -> pid_t {
        func check(_ code: Int32) throws {
            guard code == 0 else { throw WorkerError("Pipeline spawn failed (errno \(code)).") }
        }

        var actions: posix_spawn_file_actions_t?
        try check(posix_spawn_file_actions_init(&actions))
        defer { posix_spawn_file_actions_destroy(&actions) }
        try check(posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0))
        try check(posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, log.path,
                                                  O_WRONLY | O_CREAT | O_EXCL, 0o600))
        try check(posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO))

        var attr: posix_spawnattr_t?
        try check(posix_spawnattr_init(&attr))
        defer { posix_spawnattr_destroy(&attr) }
        // The CLI catches these signals via Dispatch. Children need normal signal handling.
        var defaults = sigset_t()
        sigaddset(&defaults, SIGTERM)
        sigaddset(&defaults, SIGINT)
        sigaddset(&defaults, SIGPIPE)
        var mask = sigset_t()
        try check(posix_spawnattr_setsigdefault(&attr, &defaults))
        try check(posix_spawnattr_setsigmask(&attr, &mask))
        try check(posix_spawnattr_setpgroup(&attr, 0))
        try check(posix_spawnattr_setflags(&attr, Int16(POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGDEF |
                                                       POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_CLOEXEC_DEFAULT)))

        var argv = command.map { strdup($0) } + [nil]
        var envp = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
        defer { argv.forEach { free($0) }; envp.forEach { free($0) } }
        guard !argv.dropLast().contains(nil), !envp.dropLast().contains(nil) else {
            throw WorkerError("Could not allocate pipeline arguments.")
        }
        var pid: pid_t = 0
        try check(posix_spawn(&pid, command[0], &actions, &attr, &argv, &envp))
        return pid
    }
}
