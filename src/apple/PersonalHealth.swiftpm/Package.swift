// swift-tools-version: 6.0

import AppleProductTypes
import PackageDescription

let package = Package(
    name: "Personal Health",
    platforms: [.iOS("17.0")],
    products: [
        .iOSApplication(
            name: "Personal Health",
            targets: ["PersonalHealth"],
            bundleIdentifier: "com.personalhealth.companion",
            displayVersion: "0.1.0",
            bundleVersion: "1",
            appIcon: .placeholder(icon: .pencil),
            accentColor: .presetColor(.blue),
            supportedDeviceFamilies: [.phone, .pad],
            supportedInterfaceOrientations: [
                .portrait, .landscapeLeft, .landscapeRight,
                .portraitUpsideDown(.when(deviceFamilies: [.pad]))
            ],
            additionalInfoPlistContentFilePath: "AppInfo.plist"
        )
    ],
    targets: [.executableTarget(name: "PersonalHealth", path: "App")],
    swiftLanguageModes: [.v5]
)
