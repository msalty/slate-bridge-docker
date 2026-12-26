import BridgeCore
import Foundation

/// What a run is about to write, noted before each write, for a run that never
/// gets to save its manifest: a container is killed, a disk fills up. Without
/// it the next run would take the files already written for somebody else's,
/// and write them again beside themselves, or take those it had updated for
/// edited by hand and never touch them again.
///
/// Not in slate-bridge-mac (see UPSTREAM.md).
final class Journal {
    private struct Line: Codable {
        var path: String
        var hash: String
    }

    private let url: URL
    private let handle: FileHandle

    private static func url(_ store: ManifestStore) -> URL { store.url.appendingPathExtension("journal") }

    init(_ store: ManifestStore) throws {
        url = Self.url(store)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data().write(to: url)
        handle = try FileHandle(forWritingTo: url)
    }

    func willWrite(_ path: String, _ hash: String) throws {
        try handle.write(contentsOf: JSONEncoder().encode(Line(path: path, hash: hash)) + Data("\n".utf8))
    }

    /// The manifest is saved: nothing is left to recover.
    func finish() throws {
        try handle.close()
        try FileManager.default.removeItem(at: url)
    }

    /// Puts what an unfinished run wrote into the manifest. Only a file that
    /// holds exactly the bytes noted counts, so an edit made since is still
    /// seen as one.
    static func recover(_ vault: Vault, _ store: ManifestStore, _ options: SyncOptions) throws {
        guard let data = try? Data(contentsOf: url(store)) else { return }
        var manifest = try store.load()
        for raw in data.split(separator: UInt8(ascii: "\n")) {
            // The last line may be cut short: then its file was not written.
            guard let line = try? JSONDecoder().decode(Line.self, from: Data(raw)),
                  let bytes = vault.read(line.path), Naming.sha256Hex(bytes) == line.hash,
                  let owner = Ownership(bytes) else { continue }
            let kind: Manifest.Kind = line.path.hasPrefix(options.contactsRoot + "/") ? .contact : .event
            var entry = manifest[owner.source, owner.uid]
                ?? Manifest.Entry(kind: kind, path: line.path, hash: line.hash, gen: manifest.generation)
            guard entry.released != true else { continue }
            entry.path = line.path
            entry.hash = line.hash
            manifest[owner.source, owner.uid] = entry
        }
        try store.save(manifest)
        try FileManager.default.removeItem(at: url(store))
    }
}
