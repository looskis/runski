import ArgumentParser
import Foundation
import RunskiCore

extension Runski {
    struct Pipeline: AsyncParsableCommand {
        static let configuration = CommandConfiguration(
            abstract: "Run a trusted local YAML or JSON task graph with bounded parallelism.")

        @Option(name: .long, help: "Path to a version 1 pipeline file.")
        var file: String
        @Option(name: .long, help: "New directory for private task logs and report.json.")
        var output: String?
        @Flag(name: .long, help: "Validate only, without creating files or running tasks.")
        var check = false

        func run() async throws {
            let plan = try PipelinePlan(yaml: String(contentsOfFile: file, encoding: .utf8))
            if check { print("Pipeline valid."); return }
            guard let output, !output.isEmpty else { throw ValidationError("Supply --output or use --check.") }
            let directory = URL(fileURLWithPath: output, isDirectory: true)
            let task = Task { try await plan.run(output: directory) }
            let signals = SignalWatcher([SIGINT, SIGTERM]) { task.cancel() }
            defer { signals.cancel() }
            let report = try await task.value
            for id in report.tasks.keys.sorted() {
                guard let result = report.tasks[id] else { continue }
                let timing = result.duration_s.map { String(format: " (%.3fs)", $0) } ?? ""
                print("\(id) \(result.status.rawValue)\(timing)")
            }
            if !report.success { throw ExitCode.failure }
        }
    }
}
