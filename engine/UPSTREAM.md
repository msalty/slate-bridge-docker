# Where this engine comes from

`Sources/BridgeCore`, `Sources/BridgeWriter`, `Tests/BridgeCoreTests`,
`Tests/BridgeWriterTests` and `Tests/Fixtures` are copied from
[msalty/slate-bridge-mac](https://github.com/msalty/slate-bridge-mac) at
`d9a77182d9f435761a90265850ec2ae4c2984677`. They decide what the files look
like and which files may be touched, so the Mac app and this container write
the same bytes from the same records. Change them there first, then copy them
here again, and keep these differences:

| File | Difference |
| --- | --- |
| `BridgeCore/Naming.swift` | `import Crypto` (swift-crypto) where there is no CryptoKit |
| `BridgeWriter/Journal.swift` | New: a run that is killed before saving its manifest is recovered by the next |
| `BridgeWriter/Sync.swift` | `Sync.run` and `put` keep that journal |
| `BridgeWriterTests/JournalTests.swift` | New: its tests |

`Sources/slate-bridge-engine` belongs to this repository.
