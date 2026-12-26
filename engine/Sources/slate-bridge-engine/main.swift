import BridgeCore
import BridgeWriter
import Foundation

/*
 * One sync: records JSON on the way in, a report as JSON on the way out. The
 * connectors (Python) read the accounts; this is the only code that writes
 * vault files. The input is this container's own contract, versioned, built
 * on the same record types as slate-bridge-mac's `--records`.
 *
 *   slate-bridge-engine --vault DIR --state FILE --input FILE [--explain]
 *
 * Exit status: 0 with a report on stdout (problems are in the report), 2 when
 * the sync could not run or was cut short, with the reason on stderr.
 */

struct Input: Decodable {
    static let version = 1

    struct Account: Decodable {
        var source: String
        var folder: String
        /// A kind with neither records nor a failure was not read.
        var events: [EventRecord]?
        var contacts: [ContactRecord]?
        var eventsFailed: String?
        var contactsFailed: String?
        /// Ids that are there upstream but could not be understood: their files
        /// are kept, not taken for cancelled. An id covers its occurrences too.
        var unreadable: [String]?
        var problems: [String]?
    }

    var version: Int
    var accounts: [Account]
    var homeZone: String?
    var windowStart: CivilDate?
    var attendeeCap: Int?
    /// Sources whose empty read the owner has confirmed.
    var confirmed: [String]?
}

struct Output: Encodable {
    struct Change: Encodable {
        var kind: String
        var path: String
        /// Where it came from, for a move; why, for a deletion.
        var detail: String?
    }

    var changes: [Change]
    var unchanged: Int
    var details: [String: [String]]
    var problems: [String]
    var unconfirmed: [String]
    var events: Int
    var contacts: Int

    init(_ r: SyncReport) {
        changes = r.changes.map {
            switch $0 {
            case .created(let p): Change(kind: "created", path: p)
            case .updated(let p): Change(kind: "updated", path: p)
            case .moved(let from, let to): Change(kind: "moved", path: to, detail: from)
            case .deleted(let p, let why): Change(kind: "deleted", path: p, detail: why)
            }
        }
        unchanged = r.unchanged
        details = r.details
        problems = r.problems
        unconfirmed = r.unconfirmedEmpty
        events = r.events
        contacts = r.contacts
    }
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("slate-bridge-engine: \(message)\n".utf8))
    exit(2)
}

func read<T>(_ records: [T]?, _ failure: String?) -> Read<[T]> {
    if let failure { return .failed(failure) }
    return records.map { .complete($0) } ?? .notRead
}

/// Marks what is upstream but unreadable as seen by the coming run.
func hold(_ accounts: [Input.Account], in store: ManifestStore) throws {
    guard accounts.contains(where: { !($0.unreadable ?? []).isEmpty }) else { return }
    var manifest = try store.load()
    for a in accounts {
        for id in a.unreadable ?? [] {
            for uid in (manifest.entries[a.source] ?? [:]).keys where uid == id || uid.hasPrefix(id + "/") {
                manifest.entries[a.source]?[uid]?.gen = manifest.generation + 1
            }
        }
    }
    try store.save(manifest)
}

var paths: [String: String] = [:]
var options = SyncOptions()
var args = Array(CommandLine.arguments.dropFirst())
while !args.isEmpty {
    let flag = args.removeFirst()
    if flag == "--explain" { options.explain = true; continue }
    guard ["--vault", "--state", "--input"].contains(flag) else { fail("unknown option \(flag)") }
    guard !args.isEmpty else { fail("\(flag) needs a value") }
    paths[flag] = args.removeFirst()
}
guard let vault = paths["--vault"], let state = paths["--state"], let inputPath = paths["--input"] else {
    fail("--vault, --state and --input are required")
}
var isDir: ObjCBool = false
guard FileManager.default.fileExists(atPath: vault, isDirectory: &isDir), isDir.boolValue else {
    fail("no such folder: \(vault)")
}

do {
    let input = try JSONDecoder().decode(Input.self, from: Data(contentsOf: URL(fileURLWithPath: inputPath)))
    guard input.version == Input.version else { fail("input version \(input.version), expected \(Input.version)") }
    options.homeZone = input.homeZone
    options.windowStart = input.windowStart
    options.attendeeCap = input.attendeeCap ?? AttendeeLinking.defaultCap
    options.confirmedEmpty = Set(input.confirmed ?? [])
    let accounts = input.accounts.map {
        AccountRead(source: $0.source, folder: $0.folder, contacts: read($0.contacts, $0.contactsFailed),
                    events: read($0.events, $0.eventsFailed), problems: $0.problems ?? [])
    }
    let store = ManifestStore(url: URL(fileURLWithPath: state))
    try hold(input.accounts, in: store)
    let report = try Sync.run(vault: URL(fileURLWithPath: vault, isDirectory: true), store: store,
                              accounts: accounts, options: options)
    let enc = JSONEncoder()
    enc.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
    FileHandle.standardOutput.write(try enc.encode(Output(report)) + Data("\n".utf8))
} catch {
    fail("\(error)")
}
