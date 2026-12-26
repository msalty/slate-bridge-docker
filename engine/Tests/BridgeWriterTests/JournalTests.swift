import BridgeCore
@testable import BridgeWriter
import Foundation
import Testing

/// A run killed before it saved its manifest.
@Suite struct JournalTests {
    /// Everything a run does up to saving, and nothing after.
    func killedRun(_ h: Harness) throws {
        let sync = Sync(vault: Vault(root: h.vault), manifest: try h.store.load(), options: h.options)
        sync.journal = try Journal(h.store)
        try sync.run(AccountRead.from(h.records))
    }

    func journalExists(_ h: Harness) -> Bool {
        FileManager.default.fileExists(atPath: h.store.url.path + ".journal")
    }

    @Test func filesCreatedByAKilledRunAreNotWrittenTwice() throws {
        let h = try Harness()
        try killedRun(h)
        #expect(journalExists(h))
        let before = h.tree()
        let next = try h.sync()
        #expect(next.changes.isEmpty)
        #expect(next.problems.isEmpty)
        #expect(h.tree() == before)
        #expect(!journalExists(h))
    }

    @Test func filesUpdatedByAKilledRunAreNotTakenForEdited() throws {
        let h = try Harness()
        try h.sync()
        h.editEvent("3f2a9c@fastmail.com") { $0.location = "Room 5" }
        try killedRun(h)
        h.editEvent("3f2a9c@fastmail.com") { $0.location = "Room 6" }
        let next = try h.sync()
        #expect(next.problems.isEmpty)
        #expect(h.read(designReview)!.contains("location: Room 6"))
    }

    @Test func anEditMadeAfterAKilledRunIsStillAnEdit() throws {
        let h = try Harness()
        try h.sync()
        h.editEvent("3f2a9c@fastmail.com") { $0.location = "Room 5" }
        try killedRun(h)
        let mine = h.read(designReview)! + "\nMy own line.\n"
        try h.write(designReview, mine)
        h.editEvent("3f2a9c@fastmail.com") { $0.location = "Room 6" }
        #expect(try h.sync().problems.contains { $0.contains("edited by hand") })
        #expect(h.read(designReview) == mine)
    }

    @Test func aJournalCutShortIsReadAsFarAsItGoes() throws {
        let h = try Harness()
        try killedRun(h)
        let url = URL(fileURLWithPath: h.store.url.path + ".journal")
        try (Data(contentsOf: url) + Data("{\"path\":\"Conta".utf8)).write(to: url)
        #expect(try h.sync().changes.isEmpty)
    }
}
