// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "slate-bridge-engine",
    platforms: [.macOS(.v14)],
    dependencies: [
        // CryptoKit's SHA-256 where there is no CryptoKit.
        .package(url: "https://github.com/apple/swift-crypto.git", exact: "3.12.3"),
    ],
    targets: [
        // BridgeCore and BridgeWriter are slate-bridge-mac's, kept as they are
        // there: see UPSTREAM.md before changing anything in them.
        .target(name: "BridgeCore", dependencies: [
            .product(name: "Crypto", package: "swift-crypto", condition: .when(platforms: [.linux])),
        ]),
        .target(name: "BridgeWriter", dependencies: ["BridgeCore"]),
        // This repository's own: records JSON in, report JSON out.
        .executableTarget(name: "slate-bridge-engine", dependencies: ["BridgeCore", "BridgeWriter"]),
        .testTarget(name: "BridgeCoreTests", dependencies: ["BridgeCore"]),
        .testTarget(name: "BridgeWriterTests", dependencies: ["BridgeCore", "BridgeWriter"]),
    ]
)
