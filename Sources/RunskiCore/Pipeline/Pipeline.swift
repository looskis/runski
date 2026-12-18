import Darwin
import Foundation

public struct PipelineReport: Encodable, Sendable {
    public enum Status: String, Encodable, Sendable { case success, failure, skipped, cancelled }

    public struct Result: Encodable, Sendable {
        public let status: Status
        public let start_s: TimeInterval?
        public let end_s: TimeInterval?
        public let duration_s: TimeInterval?
        public let exit: Int32?
        public let error: String?

        init(_ status: Status, start: TimeInterval? = nil, end: TimeInterval? = nil,
             exit: Int32? = nil, error: String? = nil) {
            self.status = status
            start_s = start
            end_s = end
            duration_s = start.flatMap { begin in end.map { $0 - begin } }
            self.exit = exit
            self.error = error
        }
    }

    public let version = 1
    public let success: Bool
    public let elapsed_s: TimeInterval
    public let tasks: [String: Result]
}

extension PipelinePlan {
    /// Executes a validated graph. A failed dependency skips its dependents without
    /// cancelling independent work. The caller must check the report's success flag.
    public func run(output: URL) async throws -> PipelineReport {
        guard mkdir(output.path, 0o700) == 0 else {
            throw WorkerError("Cannot create pipeline output (errno \(errno)). Use a new directory with an existing parent.")
        }
        let base = ProcessInfo.processInfo.environment.merging(env) { _, new in new }
        let start = ProcessInfo.processInfo.systemUptime
        typealias Result = PipelineReport.Result
        var results = [String: Result]()
        var pending = steps.keys.sorted()
        await withTaskGroup(of: (String, Result).self) { group in
            var running = 0
            while !pending.isEmpty || running > 0 {
                if Task.isCancelled {
                    for id in pending { results[id] = Result(.cancelled) }
                    pending.removeAll()
                }
                // Only this scheduler mutates pending and results. Each child returns
                // exactly one final state, even when the executable cannot be spawned.
                while running < parallelism, let index = pending.firstIndex(where: { id in
                    steps[id]!.needs.allSatisfy { results[$0] != nil }
                }) {
                    let id = pending.remove(at: index)
                    let step = steps[id]!
                    guard step.needs.allSatisfy({ results[$0]?.status == .success }) else {
                        results[id] = Result(.skipped)
                        continue
                    }
                    let environment = base.merging(step.env) { _, new in new }
                    let log = output.appendingPathComponent("\(id).log")
                    running += 1
                    group.addTask {
                        let begin = ProcessInfo.processInfo.systemUptime - start
                        do {
                            let code = try await PipelineProcess.run(step.command, env: environment, log: log)
                            return (id, Result(code == 0 ? .success : .failure, start: begin,
                                               end: ProcessInfo.processInfo.systemUptime - start, exit: code))
                        } catch is CancellationError {
                            return (id, Result(.cancelled, start: begin, end: ProcessInfo.processInfo.systemUptime - start))
                        } catch {
                            return (id, Result(.failure, start: begin, end: ProcessInfo.processInfo.systemUptime - start,
                                               error: String(describing: error)))
                        }
                    }
                }
                if let (id, result) = await group.next() {
                    results[id] = result
                    running -= 1
                }
            }
        }

        let report = PipelineReport(success: !Task.isCancelled && results.values.allSatisfy { $0.status == .success },
                                    elapsed_s: ProcessInfo.processInfo.systemUptime - start, tasks: results)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let url = output.appendingPathComponent("report.json")
        try encoder.encode(report).write(to: url, options: .withoutOverwriting)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        return report
    }
}
