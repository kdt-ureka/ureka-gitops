import Foundation
import Security

guard CommandLine.arguments.count == 2 else { exit(1) }
let password = FileHandle.standardInput.readDataToEndOfFile()
guard !password.isEmpty else { exit(1) }

let query: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: "Ureka Argo CD " + CommandLine.arguments[1],
    kSecAttrAccount as String: "admin",
]
let attributes = [kSecValueData as String: password]
let item = query.merging(attributes) { _, new in new }

var status = SecItemAdd(item as CFDictionary, nil)
if status == errSecDuplicateItem {
    status = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
}
exit(status == errSecSuccess ? 0 : 1)
