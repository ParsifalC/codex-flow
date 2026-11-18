import Foundation
import Combine

public enum AnalysisPreviewConfigurationError: LocalizedError {
    case missingArgument(String)
    case unknownArgument(String)
    case nonAbsolutePath(String)
    case missingPath(String)
    case notDirectory(URL)
    case invalidConfig(URL)

    public var errorDescription: String? {
        switch self {
        case let .missingArgument(name): return "Missing value for \(name)."
        case let .unknownArgument(name): return "Unknown analysis-preview option \(name)."
        case let .nonAbsolutePath(name): return "\(name) must be an absolute path."
        case let .missingPath(path): return "Analysis preview path does not exist: \(path)."
        case let .notDirectory(url): return "Analysis preview state path is not a directory: \(url.path)."
        case let .invalidConfig(url): return "Analysis preview config is not a JSON object: \(url.path)."
        }
    }
}

public struct AnalysisPreviewConfiguration: Equatable {
    public let stateDirectory: URL
    public let analysisScript: URL
    public let pythonExecutable: URL

    public init(stateDirectory: URL, analysisScript: URL, pythonExecutable: URL) {
        self.stateDirectory = stateDirectory
        self.analysisScript = analysisScript
        self.pythonExecutable = pythonExecutable
    }

    public func validated(fileManager: FileManager = .default) throws -> AnalysisPreviewConfiguration {
        let paths: [(String, URL)] = [
            ("--state-dir", stateDirectory),
            ("--analysis-script", analysisScript),
            ("--python", pythonExecutable)
        ]
        for (name, url) in paths {
            guard url.isFileURL, url.path.hasPrefix("/") else {
                throw AnalysisPreviewConfigurationError.nonAbsolutePath(name)
            }
        }

        var isDirectory = ObjCBool(false)
        guard fileManager.fileExists(atPath: stateDirectory.path, isDirectory: &isDirectory) else {
            throw AnalysisPreviewConfigurationError.missingPath(stateDirectory.path)
        }
        guard isDirectory.boolValue else {
            throw AnalysisPreviewConfigurationError.notDirectory(stateDirectory)
        }

        let configURL = stateDirectory.appendingPathComponent("config.json")
        guard fileManager.fileExists(atPath: configURL.path) else {
            throw AnalysisPreviewConfigurationError.missingPath(configURL.path)
        }
        guard let configData = try? Data(contentsOf: configURL),
              let object = try? JSONSerialization.jsonObject(with: configData),
              object is [String: Any] else {
            throw AnalysisPreviewConfigurationError.invalidConfig(configURL)
        }

        for (_, url) in paths.dropFirst() {
            guard fileManager.fileExists(atPath: url.path) else {
                throw AnalysisPreviewConfigurationError.missingPath(url.path)
            }
        }
        return self
    }

    public var viewURL: URL { stateDirectory.appendingPathComponent("view.json") }
}

public struct AnalysisCommandResult {
    public let exitCode: Int32
    public let errorSummary: String?

    public init(exitCode: Int32, errorSummary: String? = nil) {
        self.exitCode = exitCode
        self.errorSummary = errorSummary
    }
}

public protocol ConversationAnalysisCommandRunning: AnyObject {
    func run(arguments: [String], completion: @escaping (Result<AnalysisCommandResult, Error>) -> Void)
    func run(arguments: [String], stdinData: Data?, completion: @escaping (Result<AnalysisCommandResult, Error>) -> Void)
    func cancel()
}

public extension ConversationAnalysisCommandRunning {
    func run(arguments: [String], stdinData: Data?, completion: @escaping (Result<AnalysisCommandResult, Error>) -> Void) {
        run(arguments: arguments, completion: completion)
    }
}

private enum AnalysisCommandError: LocalizedError {
    case start(String)
    case exited(Int32, String?)
    case cancelled

    var errorDescription: String? {
        switch self {
        case let .start(detail): return "Could not start analysis command: \(detail)"
        case let .exited(code, detail):
            if let detail, !detail.isEmpty { return "Analysis command exited with status \(code): \(detail)" }
            return "Analysis command exited with status \(code)."
        case .cancelled: return "Analysis command was cancelled."
        }
    }
}

/// Direct argv runner used by preview actions. Stdout is drained and discarded
/// so model/transcript text cannot leak into the UI or logs.
public final class AnalysisCommandRunner: ConversationAnalysisCommandRunning {
    private let configuration: AnalysisPreviewConfiguration
    private let lock = NSLock()
    private var process: Process?
    private var finished = false
    private var completion: ((Result<AnalysisCommandResult, Error>) -> Void)?
    private var stderrData = Data()

    public init(configuration: AnalysisPreviewConfiguration) {
        self.configuration = configuration
    }

    public func run(arguments: [String], completion: @escaping (Result<AnalysisCommandResult, Error>) -> Void) {
        run(arguments: arguments, stdinData: nil, completion: completion)
    }

    public func run(
        arguments: [String],
        stdinData: Data?,
        completion: @escaping (Result<AnalysisCommandResult, Error>) -> Void
    ) {
        let process = Process()
        let stdout = Pipe()
        let stderr = Pipe()
        let stdinPipe = stdinData != nil ? Pipe() : nil
        let arguments = [configuration.analysisScript.path] + arguments

        lock.lock()
        if self.process != nil {
            lock.unlock()
            completion(.failure(AnalysisCommandError.start("another command is still running")))
            return
        }
        self.process = process
        self.finished = false
        self.completion = completion
        self.stderrData.removeAll(keepingCapacity: true)
        lock.unlock()

        process.executableURL = configuration.pythonExecutable
        process.arguments = arguments
        var environment = ProcessInfo.processInfo.environment
        let path = CodexExecutableResolver.resolve(environment: environment).pathValue
        if !path.isEmpty { environment["PATH"] = path }
        process.environment = environment
        process.standardInput = stdinPipe ?? FileHandle.nullDevice
        process.standardOutput = stdout
        process.standardError = stderr

        // Keep both pipes drained for the entire lifetime of the child. The
        // backend may emit structured progress on stdout and diagnostics on
        // stderr; neither stream is shown to the user.
        stdout.fileHandleForReading.readabilityHandler = { handle in
            _ = handle.availableData
        }
        stderr.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            self?.appendStderr(data)
        }
        process.terminationHandler = { [weak self] process in
            stdout.fileHandleForReading.readabilityHandler = nil
            stderr.fileHandleForReading.readabilityHandler = nil
            self?.finish(exitCode: process.terminationStatus)
        }

        do {
            try process.run()
            if let stdinPipe, let stdinData {
                stdinPipe.fileHandleForWriting.write(stdinData)
                try? stdinPipe.fileHandleForWriting.close()
            }
        } catch {
            if let stdinPipe { try? stdinPipe.fileHandleForWriting.close() }
            stdout.fileHandleForReading.readabilityHandler = nil
            stderr.fileHandleForReading.readabilityHandler = nil
            finish(error: AnalysisCommandError.start(error.localizedDescription))
        }
    }

    public func cancel() {
        lock.lock()
        let process = self.process
        lock.unlock()
        guard let process, process.isRunning else { return }
        process.terminate()
    }

    private func appendStderr(_ data: Data) {
        lock.lock()
        if stderrData.count < 4096 {
            stderrData.append(data.prefix(4096 - stderrData.count))
        }
        lock.unlock()
    }

    private func finish(exitCode: Int32) {
        lock.lock()
        let detail = conciseStderrLocked()
        lock.unlock()
        if exitCode == 0 {
            finish(result: .success(AnalysisCommandResult(exitCode: exitCode)))
        } else {
            finish(result: .failure(AnalysisCommandError.exited(exitCode, detail)))
        }
    }

    private func finish(error: Error) {
        finish(result: .failure(error))
    }

    private func finish(result: Result<AnalysisCommandResult, Error>) {
        lock.lock()
        guard !finished else {
            lock.unlock()
            return
        }
        finished = true
        let callback = completion
        completion = nil
        process = nil
        lock.unlock()
        callback?(result)
    }

    private func conciseStderrLocked() -> String? {
        guard let text = String(data: stderrData, encoding: .utf8) else { return nil }
        let concise = text
            .split(whereSeparator: { $0.isNewline })
            .map(String.init)
            .filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
            .last ?? ""
        guard !concise.isEmpty else { return nil }
        return String(concise.prefix(500))
    }
}

public struct AnalysisPreviewLaunchArguments {
    public let configuration: AnalysisPreviewConfiguration

    public init(arguments: [String]) throws {
        var values: [String: String] = [:]
        var index = 0
        while index < arguments.count {
            let option = arguments[index]
            guard ["--state-dir", "--analysis-script", "--python"].contains(option) else {
                throw AnalysisPreviewConfigurationError.unknownArgument(option)
            }
            let valueIndex = index + 1
            guard valueIndex < arguments.count, !arguments[valueIndex].isEmpty,
                  !arguments[valueIndex].hasPrefix("--") else {
                throw AnalysisPreviewConfigurationError.missingArgument(option)
            }
            guard arguments[valueIndex].hasPrefix("/") else {
                throw AnalysisPreviewConfigurationError.nonAbsolutePath(option)
            }
            values[option] = arguments[valueIndex]
            index += 2
        }
        guard let state = values["--state-dir"],
              let script = values["--analysis-script"],
              let python = values["--python"] else {
            throw AnalysisPreviewConfigurationError.missingArgument("--state-dir, --analysis-script, and --python")
        }
        configuration = AnalysisPreviewConfiguration(
            stateDirectory: URL(fileURLWithPath: state),
            analysisScript: URL(fileURLWithPath: script),
            pythonExecutable: URL(fileURLWithPath: python)
        )
    }
}

public final class ConversationAnalysisService: ObservableObject {
    @Published public private(set) var projection: ConversationAnalysisProjection
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var commandErrorMessage: String?
    @Published public private(set) var isWatching = false

    public let configuration: AnalysisPreviewConfiguration
    public var autoWorkOnAction: Bool = false
    private let runner: ConversationAnalysisCommandRunning
    private let readQueue = DispatchQueue(label: "com.codex.flow.analysis-preview.read", qos: .utility)
    private let processLock = NSLock()
    private var workProcess: Process?
    private var timer: DispatchSourceTimer?
    private var lastViewData: Data?

    public init(
        configuration: AnalysisPreviewConfiguration,
        runner: ConversationAnalysisCommandRunning? = nil
    ) {
        self.configuration = configuration
        self.runner = runner ?? AnalysisCommandRunner(configuration: configuration)
        projection = ConversationAnalysisProjection(snapshot: AnalysisSnapshot())
    }

    deinit { stop() }

    public func start() {
        guard !isWatching else { return }
        do {
            _ = try configuration.validated()
        } catch {
            publishError(error.localizedDescription)
            return
        }
        isWatching = true
        reload(force: true)

        let timer = DispatchSource.makeTimerSource(queue: readQueue)
        timer.schedule(deadline: .now(), repeating: .seconds(1), leeway: .milliseconds(100))
        timer.setEventHandler { [weak self] in self?.reload(force: false) }
        self.timer = timer
        timer.resume()
    }

    public func stop() {
        timer?.setEventHandler {}
        timer?.cancel()
        timer = nil
        runner.cancel()
        cancelBackgroundWork()
        if isWatching { isWatching = false }
    }

    public func reloadNow() {
        reload(force: true)
    }

    public func select(turnID: String) {
        applyOnMain { [weak self] in
            _ = self?.projection.select(turnID: turnID)
        }
    }

    public func selectLatest() {
        applyOnMain { [weak self] in self?.projection.selectLatest() }
    }

    @discardableResult
    public func performForTurn(_ command: String, sessionID: String?, turnID: String?, kind: AnalysisJobKind? = nil) -> Bool {
        guard let scoped = projection.snapshot.projection(sessionID: sessionID, turnID: turnID,
                    privacyMode: projection.privacyMode), !scoped.privacyMode, scoped.snapshot.enabled,
              let turnID else { return false }
        if command == "retry", let kind, let jobID = scoped.retryJobID(for: kind) {
            execute(["retry", "--state-dir", configuration.stateDirectory.path, "--job-id", jobID], completion: nil)
        } else if command == "extract-skill" || command == "analyze-turn" {
            execute([command, "--state-dir", configuration.stateDirectory.path, "--turn-id", turnID], completion: nil)
        } else { return false }
        return true
    }

    public func exportDraft(_ markdown: String, sessionID: String?, turnID: String?, jobID: String?, to url: URL) -> Bool {
        guard let scoped = projection.snapshot.projection(sessionID: sessionID, turnID: turnID,
                    privacyMode: projection.privacyMode), scoped.canExportSkill,
              scoped.selectedSkill?.jobID == jobID, !markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return false }
        do { try Data(markdown.utf8).write(to: url, options: .atomic); return true }
        catch { return false }
    }

    public func installDraft(
        _ markdown: String,
        sessionID: String?,
        turnID: String?,
        jobID: String?,
        codexHome: URL? = nil,
        completion: @escaping (Result<String, Error>) -> Void
    ) {
        guard let scoped = projection.snapshot.projection(sessionID: sessionID, turnID: turnID, privacyMode: projection.privacyMode),
              scoped.canExportSkill,
              scoped.selectedSkill?.jobID == jobID,
              !markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            completion(.failure(AnalysisCommandError.start("invalid_skill_draft")))
            return
        }
        var args = [
            "install-skill",
            "--state-dir", configuration.stateDirectory.path,
            "--turn-id", turnID ?? "",
            "--stdin-markdown",
        ]
        if let codexHome {
            args += ["--codex-home", codexHome.path]
        }
        let python = configuration.pythonExecutable
        let script = configuration.analysisScript
        let inputData = Data(markdown.utf8)
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = AnalysisScriptClient.runJSON(
                python: python,
                script: script,
                arguments: args,
                stdinData: inputData
            )
            self?.applyOnMain {
                switch result {
                case let .success(object):
                    let path = (object["path"] as? String) ?? (object["name"] as? String) ?? "SKILL.md"
                    completion(.success(path))
                case let .failure(error):
                    completion(.failure(error))
                }
            }
        }
    }

    public func setPrivacyMode(_ enabled: Bool) {
        applyOnMain { [weak self] in
            guard let self else { return }
            let previous = self.projection.privacyMode
            self.projection.setPrivacyMode(enabled)
            guard enabled != previous else { return }
            if enabled {
                self.runner.cancel()
                self.cancelBackgroundWork()
                self.runBackgroundStateCommand("pause")
            } else {
                self.runBackgroundStateCommand("resume")
            }
        }
    }

    @discardableResult
    public func analyzeSelectedTurn(completion: ((Result<Void, Error>) -> Void)? = nil) -> Bool {
        guard !projection.privacyMode, let turnID = projection.selectedTurnID else { return false }
        execute(["analyze-turn", "--state-dir", configuration.stateDirectory.path, "--turn-id", turnID], completion: completion)
        return true
    }

    @discardableResult
    public func extractSkill(completion: ((Result<Void, Error>) -> Void)? = nil) -> Bool {
        guard projection.canExtractSkill, let turnID = projection.selectedTurnID else { return false }
        execute(["extract-skill", "--state-dir", configuration.stateDirectory.path, "--turn-id", turnID], completion: completion)
        return true
    }

    @discardableResult
    public func retry(kind: AnalysisJobKind, completion: ((Result<Void, Error>) -> Void)? = nil) -> Bool {
        guard !projection.privacyMode,
              let jobID = projection.retryJobID(for: kind) else { return false }
        execute(["retry", "--state-dir", configuration.stateDirectory.path, "--job-id", jobID], completion: completion)
        return true
    }

    @discardableResult
    public func exportSelectedSkill(to url: URL) -> Bool {
        guard !projection.privacyMode else { return false }
        return projection.exportSkill(to: url)
    }

    @discardableResult
    public func exportSkillDraft(_ markdown: String, to url: URL) -> Bool {
        guard !projection.privacyMode,
              projection.canExportSkill,
              !markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return false
        }
        do {
            try Data(markdown.utf8).write(to: url, options: .atomic)
            return true
        } catch {
            return false
        }
    }

    private func execute(
        _ arguments: [String],
        completion: ((Result<Void, Error>) -> Void)?
    ) {
        runner.run(arguments: arguments) { [weak self] result in
            switch result {
            case .success:
                self?.applyOnMain { self?.commandErrorMessage = nil }
                self?.reload(force: true)
                if self?.autoWorkOnAction == true,
                   self?.projection.privacyMode == false,
                   let cmd = arguments.first,
                   ["analyze-turn", "extract-skill", "retry"].contains(cmd) {
                    self?.triggerWorkOnce()
                }
                completion?(.success(()))
            case let .failure(error):
                self?.publishCommandError(error.localizedDescription)
                completion?(.failure(error))
            }
        }
    }

    private func cancelBackgroundWork() {
        processLock.lock()
        let proc = workProcess
        workProcess = nil
        processLock.unlock()
        if let proc, proc.isRunning { proc.terminate() }
    }

    private func triggerWorkOnce() {
        let python = configuration.pythonExecutable
        let script = configuration.analysisScript
        let statePath = configuration.stateDirectory.path
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self, !self.projection.privacyMode else { return }
            let proc = Process()
            proc.executableURL = python
            proc.arguments = [script.path, "work", "--once", "--state-dir", statePath]
            var env = ProcessInfo.processInfo.environment
            let path = CodexExecutableResolver.resolve(environment: env).pathValue
            if !path.isEmpty { env["PATH"] = path }
            proc.environment = env
            proc.standardInput = FileHandle.nullDevice
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
            self.processLock.lock()
            if let existing = self.workProcess, existing.isRunning {
                self.processLock.unlock()
                return
            }
            self.workProcess = proc
            self.processLock.unlock()
            try? proc.run()
            proc.waitUntilExit()
            self.processLock.lock()
            if self.workProcess === proc { self.workProcess = nil }
            self.processLock.unlock()
            self.reload(force: true)
        }
    }

    private func runBackgroundStateCommand(_ command: String) {
        let python = configuration.pythonExecutable
        let script = configuration.analysisScript
        let statePath = configuration.stateDirectory.path
        DispatchQueue.global(qos: .utility).async { [weak self] in
            _ = AnalysisScriptClient.runJSON(
                python: python,
                script: script,
                arguments: [command, "--state-dir", statePath],
                stdinData: nil
            )
            self?.reload(force: true)
        }
    }

    private func reload(force: Bool) {
        readQueue.async { [weak self] in
            guard let self else { return }
            do {
                let data = try Data(contentsOf: self.configuration.viewURL)
                if !force, data == self.lastViewData { return }
                let snapshot = try JSONDecoder().decode(AnalysisSnapshot.self, from: data)
                self.lastViewData = data
                self.applyOnMain {
                    self.projection.update(snapshot: snapshot)
                    self.errorMessage = nil
                }
            } catch {
                // A missing/partial view should not erase a useful snapshot
                // already on screen. The backend's source_error remains visible
                // when its next complete atomic replacement arrives.
                self.publishError(self.concise(error))
            }
        }
    }

    private func applyOnMain(_ body: @escaping () -> Void) {
        if Thread.isMainThread { body() }
        else { DispatchQueue.main.async(execute: body) }
    }

    private func publishError(_ message: String) {
        applyOnMain { [weak self] in self?.errorMessage = message }
    }

    private func publishCommandError(_ message: String) {
        applyOnMain { [weak self] in self?.commandErrorMessage = message }
    }

    private func concise(_ error: Error) -> String {
        String(error.localizedDescription.split(whereSeparator: { $0.isNewline }).first ?? "Analysis snapshot could not be loaded.")
    }
}

public enum AnalysisScriptClient {
    public struct RuntimePaths {
        public let codexHome: URL
        public let python: URL
        public let analysisScript: URL
    }

    public static func runJSON(
        python: URL,
        script: URL,
        arguments: [String],
        stdinData: Data? = nil,
        timeout: TimeInterval = 15.0
    ) -> Result<[String: Any], Error> {
        let process = Process()
        let stdout = Pipe()
        let stderr = Pipe()
        let stdinPipe = stdinData != nil ? Pipe() : nil
        process.executableURL = python
        process.arguments = [script.path] + arguments
        var environment = ProcessInfo.processInfo.environment
        let path = CodexExecutableResolver.resolve(environment: environment).pathValue
        if !path.isEmpty { environment["PATH"] = path }
        process.environment = environment
        process.standardInput = stdinPipe ?? FileHandle.nullDevice
        process.standardOutput = stdout
        process.standardError = stderr

        let stdoutLock = NSLock()
        var outData = Data()
        var errData = Data()
        let maxBytes = 1_048_576
        stdout.fileHandleForReading.readabilityHandler = { handle in
            let chunk = handle.availableData
            guard !chunk.isEmpty else { return }
            stdoutLock.lock()
            if outData.count < maxBytes { outData.append(chunk.prefix(maxBytes - outData.count)) }
            stdoutLock.unlock()
        }
        stderr.fileHandleForReading.readabilityHandler = { handle in
            let chunk = handle.availableData
            guard !chunk.isEmpty else { return }
            stdoutLock.lock()
            if errData.count < 8192 { errData.append(chunk.prefix(8192 - errData.count)) }
            stdoutLock.unlock()
        }

        let done = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in done.signal() }
        do {
            try process.run()
            if let stdinPipe, let stdinData {
                stdinPipe.fileHandleForWriting.write(stdinData)
                try? stdinPipe.fileHandleForWriting.close()
            }
        } catch {
            if let stdinPipe { try? stdinPipe.fileHandleForWriting.close() }
            stdout.fileHandleForReading.readabilityHandler = nil
            stderr.fileHandleForReading.readabilityHandler = nil
            return .failure(error)
        }

        if done.wait(timeout: .now() + timeout) == .timedOut {
            if process.isRunning { process.terminate() }
            _ = done.wait(timeout: .now() + 0.5)
            stdout.fileHandleForReading.readabilityHandler = nil
            stderr.fileHandleForReading.readabilityHandler = nil
            return .failure(NSError(domain: "FlowPilot.Analysis", code: -1, userInfo: [NSLocalizedDescriptionKey: "timeout"]))
        }
        stdout.fileHandleForReading.readabilityHandler = nil
        stderr.fileHandleForReading.readabilityHandler = nil
        let trailingOut = stdout.fileHandleForReading.readDataToEndOfFile()
        let trailingErr = stderr.fileHandleForReading.readDataToEndOfFile()
        stdoutLock.lock()
        if outData.count < maxBytes { outData.append(trailingOut.prefix(maxBytes - outData.count)) }
        if errData.count < 8192 { errData.append(trailingErr.prefix(8192 - errData.count)) }
        let finalOut = outData
        let finalErr = errData
        stdoutLock.unlock()

        if process.terminationStatus != 0 {
            let errText = String(data: finalErr, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
            if let errText, let errDataObj = errText.data(using: .utf8),
               let jsonObj = try? JSONSerialization.jsonObject(with: errDataObj) as? [String: Any],
               let code = jsonObj["error"] as? String {
                return .failure(NSError(domain: "FlowPilot.Analysis", code: Int(process.terminationStatus), userInfo: [NSLocalizedDescriptionKey: code]))
            }
            return .failure(NSError(domain: "FlowPilot.Analysis", code: Int(process.terminationStatus), userInfo: [NSLocalizedDescriptionKey: errText?.isEmpty == false ? errText! : "exit \(process.terminationStatus)"]))
        }

        guard let object = (try? JSONSerialization.jsonObject(with: finalOut)) as? [String: Any] else {
            return .failure(NSError(domain: "FlowPilot.Analysis", code: -2, userInfo: [NSLocalizedDescriptionKey: "invalid_json"]))
        }
        return .success(object)
    }

    public static func discoverRuntime(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> RuntimePaths? {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser
        let codexHome: URL
        if let configured = environment["CODEX_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !configured.isEmpty {
            codexHome = URL(fileURLWithPath: (configured as NSString).expandingTildeInPath)
        } else {
            codexHome = home.appendingPathComponent(".codex")
        }

        var scriptCandidates: [URL] = [
            codexHome.appendingPathComponent("codex-flow/analysis.py")
        ]
        if let sourceText = try? String(contentsOf: codexHome.appendingPathComponent("codex-flow/source"), encoding: .utf8) {
            let trimmed = sourceText.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                scriptCandidates.append(URL(fileURLWithPath: trimmed).appendingPathComponent("scripts/analysis.py"))
            }
        }
        scriptCandidates.append(URL(fileURLWithPath: fm.currentDirectoryPath).appendingPathComponent("scripts/analysis.py"))
        guard let script = scriptCandidates.first(where: { fm.isExecutableFile(atPath: $0.path) || fm.fileExists(atPath: $0.path) }) else {
            return nil
        }

        var pythonCandidates: [URL] = []
        if let path = environment["PATH"] {
            for dir in path.split(separator: ":") {
                pythonCandidates.append(URL(fileURLWithPath: String(dir)).appendingPathComponent("python3"))
            }
        }
        pythonCandidates.append(contentsOf: [
            URL(fileURLWithPath: "/opt/homebrew/bin/python3"),
            URL(fileURLWithPath: "/usr/local/bin/python3"),
            URL(fileURLWithPath: "/usr/bin/python3"),
        ])
        guard let python = pythonCandidates.first(where: { fm.isExecutableFile(atPath: $0.path) }) else {
            return nil
        }
        return RuntimePaths(codexHome: codexHome, python: python, analysisScript: script)
    }

    public static func loadGlobalUsage(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> AnalysisGlobalUsageSummary? {
        guard let runtime = discoverRuntime(environment: environment) else { return nil }
        switch runJSON(
            python: runtime.python,
            script: runtime.analysisScript,
            arguments: ["usage-summary", "--codex-home", runtime.codexHome.path]
        ) {
        case let .success(object):
            guard let data = try? JSONSerialization.data(withJSONObject: object),
                  let summary = try? JSONDecoder().decode(AnalysisGlobalUsageSummary.self, from: data) else {
                return nil
            }
            return summary
        case .failure:
            return nil
        }
    }
}

public final class LiveConversationAnalysisCoordinator {
    private weak var state: OverlayState?
    private let codexHome: URL
    private let python: URL
    private let analysisScript: URL
    private let queue = DispatchQueue(label: "com.codex.flow.analysis.live", qos: .utility)
    private let lock = NSLock()
    private var cancellables: Set<AnyCancellable> = []
    private var activeSessionID: String?
    private var activeStateDir: URL?
    private var activeAutoExtract: Bool = false
    private var activeTurnIdentity: String?
    private var watchProcess: Process?
    private var isStopped = false

    public init(state: OverlayState, codexHome: URL, python: URL, analysisScript: URL) {
        self.state = state
        self.codexHome = codexHome
        self.python = python
        self.analysisScript = analysisScript
    }

    public func start() {
        applyOnMain { [weak self] in
            guard let self, let state = self.state else { return }
            state.isLiveTelemetryCoordinatorAttached = true
            state.liveAnalysisCoordinator = self

            Publishers.CombineLatest3(state.$latestRun, state.$inspectedRun, state.$selectedTurnIdentity)
                .debounce(for: .milliseconds(150), scheduler: DispatchQueue.main)
                .sink { [weak self] _, _, _ in
                    self?.scheduleReconcile()
                }
                .store(in: &self.cancellables)
            self.scheduleReconcile()
        }
        refreshGlobalUsage()
    }

    public func stop() {
        lock.lock()
        isStopped = true
        lock.unlock()
        cancellables.removeAll()
        stopWatchProcess()
    }

    public func setPrivacyMode(_ enabled: Bool) {
        if enabled {
            stopWatchProcess()
        } else {
            queue.async { [weak self] in
                guard let self, let dir = self.activeStateDir, self.activeAutoExtract else { return }
                self.startWatchProcess(stateDir: dir)
            }
        }
    }

    private func scheduleReconcile() {
        guard let state else { return }
        let targetSession = state.inspectedRun?.sessionId ?? state.selectedRun?.sessionId ?? state.latestRun?.sessionId
        let targetTurn = state.selectedTurnIdentity
        let privacyMode = state.isPrivacyMode
        guard let targetSession, !targetSession.isEmpty else { return }
        queue.async { [weak self] in
            self?.reconcile(sessionID: targetSession, turnIdentity: targetTurn, privacyMode: privacyMode)
        }
    }

    private func reconcile(sessionID: String, turnIdentity: String?, privacyMode: Bool) {
        lock.lock()
        let stopped = isStopped
        lock.unlock()
        guard !stopped else { return }

        let resolveResult = AnalysisScriptClient.runJSON(
            python: python,
            script: analysisScript,
            arguments: ["resolve-session", "--session-id", sessionID, "--codex-home", codexHome.path]
        )
        guard case let .success(resolved) = resolveResult else { return }

        let enabled = (resolved["enabled"] as? Bool) ?? true
        if !enabled {
            stopWatchProcess()
            activeSessionID = nil
            activeStateDir = nil
            applyOnMain { [weak self] in self?.state?.detachAnalysis() }
            return
        }

        guard let statePath = resolved["state_dir"] as? String, !statePath.isEmpty,
              let transcriptPath = resolved["transcript"] as? String, !transcriptPath.isEmpty else {
            return
        }
        let stateDir = URL(fileURLWithPath: statePath)
        let autoExtract = (resolved["auto_extract"] as? Bool) ?? false
        let model = (resolved["model"] as? String) ?? "auto"
        let codexBin = (resolved["codex_bin"] as? String) ?? "codex"
        let timeoutSeconds = (resolved["timeout_seconds"] as? NSNumber)?.intValue ?? 90
        let dailyLimit = (resolved["daily_call_limit"] as? NSNumber)?.intValue ?? 60

        let configURL = stateDir.appendingPathComponent("config.json")
        let needsConfigure = activeSessionID != sessionID || !FileManager.default.fileExists(atPath: configURL.path)
        if needsConfigure {
            stopWatchProcess()
            var configureArgs = [
                "configure",
                "--state-dir", stateDir.path,
                "--transcript", transcriptPath,
                "--session-id", sessionID,
                "--model", model,
                "--auth-home", codexHome.path,
                "--codex-bin", codexBin,
                "--timeout", String(max(5, timeoutSeconds)),
                "--daily-call-limit", String(max(0, dailyLimit)),
            ]
            configureArgs.append(autoExtract ? "--auto-extract" : "--no-auto-extract")
            guard case .success = AnalysisScriptClient.runJSON(python: python, script: analysisScript, arguments: configureArgs) else {
                return
            }
            activeSessionID = sessionID
            activeStateDir = stateDir
            activeAutoExtract = autoExtract
            activeTurnIdentity = turnIdentity

            let cfg = AnalysisPreviewConfiguration(stateDirectory: stateDir, analysisScript: analysisScript, pythonExecutable: python)
            let service = ConversationAnalysisService(configuration: cfg)
            service.autoWorkOnAction = !autoExtract
            applyOnMain { [weak self] in
                guard let self, let state = self.state, !self.isStopped else { return }
                state.attachAnalysis(service)
            }
            if autoExtract && !privacyMode {
                startWatchProcess(stateDir: stateDir)
            }
            refreshGlobalUsage()
        } else if activeTurnIdentity != turnIdentity {
            activeTurnIdentity = turnIdentity
            _ = AnalysisScriptClient.runJSON(
                python: python,
                script: analysisScript,
                arguments: ["sync", "--state-dir", stateDir.path]
            )
            applyOnMain { [weak self] in self?.state?.analysisService?.reloadNow() }
            refreshGlobalUsage()
        }
    }

    private func startWatchProcess(stateDir: URL) {
        lock.lock()
        if isStopped {
            lock.unlock()
            return
        }
        if let existing = watchProcess, existing.isRunning {
            lock.unlock()
            return
        }
        let proc = Process()
        proc.executableURL = python
        proc.arguments = [analysisScript.path, "watch", "--state-dir", stateDir.path]
        var env = ProcessInfo.processInfo.environment
        let path = CodexExecutableResolver.resolve(environment: env).pathValue
        if !path.isEmpty { env["PATH"] = path }
        proc.environment = env
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        watchProcess = proc
        lock.unlock()

        proc.terminationHandler = { [weak self] exited in
            self?.lock.lock()
            if self?.watchProcess === exited { self?.watchProcess = nil }
            self?.lock.unlock()
        }
        try? proc.run()
    }

    private func stopWatchProcess() {
        lock.lock()
        let proc = watchProcess
        watchProcess = nil
        lock.unlock()
        if let proc, proc.isRunning {
            proc.terminate()
        }
    }

    private func refreshGlobalUsage() {
        let env = ["CODEX_HOME": codexHome.path]
        queue.async { [weak self] in
            guard let summary = AnalysisScriptClient.loadGlobalUsage(environment: env) else { return }
            self?.applyOnMain { self?.state?.analysisGlobalUsage = summary }
        }
    }

    private func applyOnMain(_ body: @escaping () -> Void) {
        if Thread.isMainThread { body() }
        else { DispatchQueue.main.async(execute: body) }
    }
}
