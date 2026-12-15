// Native setup. Never accept passwords via argv or send them back to a browser.
// Loaded by the same local Python interpreter in the setup and web processes.
import AppKit
import Foundation
import LocalAuthentication
import Security

private let service = "local.drapo.google-play.v1"

private struct Login: Codable {
    let email: String
    let password: String
    let standardTerms: Bool
}

private struct Vault {
    let serviceName: String

    var selector: [String:Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: serviceName,
         kSecAttrAccount as String: "Drapo Play",
         kSecAttrSynchronizable as String: false]
    }

    func fetch(_ secret: Bool, _ result: inout CFTypeRef?) -> OSStatus {
        var query = selector
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        query[(secret ? kSecReturnData : kSecReturnAttributes) as String] = true
        // A job may run unattended. Never let a hidden keychain prompt block a lease.
        let auth = LAContext()
        auth.interactionNotAllowed = true
        query[kSecUseAuthenticationContext as String] = auth
        return SecItemCopyMatching(query as CFDictionary, &result)
    }

    func save(_ login: Login) -> OSStatus {
        guard let bytes = try? JSONEncoder().encode(login), bytes.count < 8192 else {
            return errSecParam
        }
        let values: [String:Any] = [kSecValueData as String: bytes,
                                  kSecAttrLabel as String: "Drapo · Google Play"]
        let update = SecItemUpdate(selector as CFDictionary, values as CFDictionary)
        if update != errSecItemNotFound { return update }
        return SecItemAdd(selector.merging(values) { _, v in v } as CFDictionary, nil)
    }

    func clear() -> OSStatus {
        SecItemDelete(selector as CFDictionary)
    }
}

private let store = Vault(serviceName: service)

@_cdecl("drapo_play_status")
public func status() -> Int32 {
    autoreleasepool {
        var result: CFTypeRef?
        let rc = store.fetch(false, &result)
        if rc == errSecSuccess { return 1 }
        return rc == errSecItemNotFound ? 0 : -1
    }
}

@_cdecl("drapo_play_read")
public func readItem(_ output: UnsafeMutablePointer<UInt8>, _ capacity: Int32) -> Int32 {
    autoreleasepool {
        var result: CFTypeRef?
        guard store.fetch(true, &result) == errSecSuccess, let bytes = result as? Data,
              bytes.count > 0, bytes.count < Int(capacity) else { return -1 }
        bytes.copyBytes(to: output, count: bytes.count)
        return Int32(bytes.count)
    }
}

private func notice(_ title: String, _ details: String, destructive: Bool = false) -> Bool {
    let alert = NSAlert()
    alert.messageText = title
    alert.informativeText = details
    if destructive {
        alert.addButton(withTitle: "取消")
        alert.addButton(withTitle: "移除")
    } else {
        alert.addButton(withTitle: "好")
    }
    return alert.runModal() == .alertSecondButtonReturn
}

private func installEditMenu(_ app: NSApplication) {
    let menu = NSMenu()
    let item = menu.addItem(withTitle: "編輯", action: nil, keyEquivalent: "")
    let edit = NSMenu(title: "編輯")
    for (title, selector, key) in [("複製","copy:","c"), ("貼上","paste:","v"), ("全選","selectAll:","a")] {
        edit.addItem(withTitle: title, action: Selector(selector), keyEquivalent: key)
    }
    item.submenu = edit
    app.mainMenu = menu
}

@_cdecl("drapo_play_configure")
public func configure() -> Int32 {
    guard Thread.isMainThread else { return -1 }
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    installEditMenu(app)
    app.activate(ignoringOtherApps: true)

    let dialog = NSAlert()
    let existing = status() == 1
    dialog.messageText = existing ? "更改 Google Play 帳戶" : "Drapo · 設定 Google Play 帳戶"
    dialog.informativeText = "請用可下載日版遊戲的專用帳戶。帳密保存在本機鑰匙圈，登入時經 Clousd 傳到新雲手機。Android 可能同步郵件與聯絡人，請勿使用私人主帳戶。"
    let group = NSView(frame: NSRect(x: 0, y: 0, width: 436, height: 192))
    let email = NSTextField()
    let password = NSSecureTextField()
    for (title, field, y) in [("Google 登入電郵", email, 140), ("密碼", password as NSTextField, 78)] {
        let label = NSTextField(labelWithString: title)
        label.frame = NSRect(x: 0, y: y + 30, width: 435, height: 18)
        field.frame = NSRect(x: 0, y: y, width: 435, height: 27)
        field.usesSingleLineMode = true
        group.addSubview(label)
        group.addSubview(field)
    }
    email.placeholderString = "name@example.com"
    password.placeholderString = "不需要提供任何驗證碼"
    let permission = NSButton(checkboxWithTitle: "允許新租戶的專屬 Clousd 手機使用此帳戶登入及安裝 DP", target: nil, action: nil)
    permission.frame = NSRect(x: 0, y: 40, width: 435, height: 24)
    let terms = NSButton(checkboxWithTitle: "允許在登入時同意 Google 和 Google Play 標準條款（選填）", target: nil, action: nil)
    terms.frame = NSRect(x: 0, y: 12, width: 435, height: 24)
    group.addSubview(permission)
    group.addSubview(terms)
    dialog.accessoryView = group
    dialog.addButton(withTitle: "儲存至鑰匙圈")
    dialog.addButton(withTitle: "取消").keyEquivalent = "\u{1b}"
    if existing { dialog.addButton(withTitle: "移除已儲存帳戶") }
    dialog.window.initialFirstResponder = email
    email.nextKeyView = password
    password.nextKeyView = permission
    defer { email.stringValue = ""; password.stringValue = "" }
    while true {
        let result = dialog.runModal()
        if existing && result == .alertThirdButtonReturn {
            if !notice("移除本機儲存的登入資料？", "已經登入的雲手機不會登出。其他新手機將暫停自動登入。", destructive: true) { return 0 }
            let rc = store.clear()
            if rc == errSecSuccess || rc == errSecItemNotFound { return 2 }
            _ = notice("未能移除", "請解鎖登入鑰匙圈後再試。")
            return -1
        }
        if result != .alertFirstButtonReturn { return 0 }
        let address = email.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard address.utf8.count <= 254,
              address.range(of: #"^[^\s@]+@[^\s@]+\.[^\s@]+$"#, options: .regularExpression) != nil,
              (1...1024).contains(password.stringValue.utf8.count),
              password.stringValue.rangeOfCharacter(from: .controlCharacters) == nil,
              permission.state == .on else {
            _ = notice("請核對資料", "請填寫登入電郵、密碼並勾選使用授權。")
            continue
        }
        let rc = store.save(Login(email: address, password: password.stringValue, standardTerms: terms.state == .on))
        password.stringValue = ""
        if rc == errSecSuccess {
            _ = notice("已儲存 Google Play 帳戶", "可以回到 Drapo 啟動新手機。此步驟沒有開機或測試 Google 登入。")
            return 1
        }
        _ = notice("未能儲存帳戶", "請確認登入鑰匙圈已解鎖後再試。")
        return -1
    }
}

#if PLAY_VAULT_TEST
// A throwaway service ID cannot touch the user's configured profile.
@_cdecl("drapo_ephemeral_keychain_test")
public func roundTrip() -> Int32 {
    let test = Vault(serviceName: "local.drapo.test." + UUID().uuidString)
    defer { _ = test.clear() }
    var result: CFTypeRef?
    guard test.fetch(false, &result) == errSecItemNotFound else { return -1 }
    for permission in [false, true] {
        let login = Login(email: "sample@example.invalid", password: UUID().uuidString, standardTerms: permission)
        guard test.save(login) == errSecSuccess else { return -2 }
        guard test.fetch(false, &result) == errSecSuccess,
              test.fetch(true, &result) == errSecSuccess, let data = result as? Data,
              let checked = try? JSONDecoder().decode(Login.self, from: data),
              checked.email == login.email, checked.password == login.password,
              checked.standardTerms == permission else { return -3 }
    }
    guard test.clear() == errSecSuccess, test.fetch(false, &result) == errSecItemNotFound else { return -4 }
    return 0
}
#endif
