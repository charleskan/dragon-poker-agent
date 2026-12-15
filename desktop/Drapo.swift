import AppKit
import WebKit
import Foundation
import UniformTypeIdentifiers

// The window loads only its bundled files. One private pipe is shared with
// the current Python process. There is no HTTP server and no remote page.
final class Drapo: NSObject, NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    let root = Bundle.main.bundleURL.deletingLastPathComponent()
    let engine = Process()
    let toEngine = Pipe()
    let fromEngine = Pipe()
    let test = CommandLine.arguments.contains("--self-test")
    var window: NSWindow!
    var view: WKWebView!
    var entry: URL!
    var quitting = false
    var needsPowerCheck = false
    var ended = false
    var verified = false
    var testFailed = false

    func applicationDidFinishLaunching(_ note: Notification) {
        NSApp.appearance = NSAppearance(named: .darkAqua)
        installMenu()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.add(self, name:"drapo")
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        view = WKWebView(frame:.zero, configuration:config)
        view.navigationDelegate = self
        view.allowsMagnification = false
        let bounds = NSScreen.main?.visibleFrame.size ?? CGSize(width:1260,height:860)
        let frame = NSRect(x:0,y:0,width:min(1180,bounds.width-42),height:min(795,bounds.height-60))
        window = NSWindow(contentRect:frame,styleMask:[.titled,.closable,.miniaturizable,.resizable],backing:.buffered,defer:false)
        window.title = "Drapo"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isReleasedWhenClosed = false
        window.contentMinSize = CGSize(width:910,height:610)
        window.contentView = view
        window.delegate = self
        window.backgroundColor = NSColor(srgbRed:13/255,green:19/255,blue:32/255,alpha:1)
        view.underPageBackgroundColor = window.backgroundColor
        window.center()
        if test {
            window.alphaValue = 0
            window.orderFrontRegardless()
            DispatchQueue.main.asyncAfter(deadline:.now()+18) { [weak self] in
                guard let app=self, !app.verified else {return}
                app.failTest("等待本機試跑逾時")
            }
        } else {
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps:true)
        }
        entry = Bundle.main.resourceURL!.appendingPathComponent("web/index.html")
        do {
            try startEngine()
            view.loadFileURL(entry,allowingReadAccessTo:entry.deletingLastPathComponent())
        } catch {
            ended=true
            if test {failTest("無法啟動本機程式");return}
            let alert=NSAlert()
            alert.messageText="無法啟動 Drapo"
            alert.informativeText="請將 App 保留在原專案資料夾，並開啟 Drapo.command 重新建立。"
            alert.runModal()
            NSApp.terminate(nil)
        }
    }

    func installMenu() {
        let main = NSMenu()
        func submenu(_ title:String) -> NSMenu {
            let item = NSMenuItem()
            main.addItem(item)
            let menu = NSMenu(title:title)
            item.submenu=menu
            return menu
        }
        let app=submenu("Drapo")
        app.addItem(withTitle:"隱藏 Drapo",action:#selector(NSApplication.hide(_:)),keyEquivalent:"h")
        app.addItem(.separator())
        app.addItem(withTitle:"結束 Drapo",action:#selector(NSApplication.terminate(_:)),keyEquivalent:"q")
        let edit=submenu("編輯")
        for (title,method,key) in [("復原","undo:","z"),("剪下","cut:","x"),("拷貝","copy:","c"),("貼上","paste:","v"),("全選","selectAll:","a")] {
            edit.addItem(withTitle:title,action:Selector(method),keyEquivalent:key)
        }
        let win=submenu("視窗")
        win.addItem(withTitle:"最小化",action:#selector(NSWindow.performMiniaturize(_:)),keyEquivalent:"m")
        win.addItem(withTitle:"關閉",action:#selector(NSWindow.performClose(_:)),keyEquivalent:"w")
        NSApp.windowsMenu=win
        NSApp.mainMenu=main
    }

    func startEngine() throws {
        engine.executableURL=root.appendingPathComponent(".venv/bin/python")
        engine.currentDirectoryURL=root
        engine.arguments=["-u","-m","scripts.dashboard"] + (test ? ["--offline-only"] : [])
        engine.environment=ProcessInfo.processInfo.environment.merging(["PYTHONUTF8":"1","PYTHONNOUSERSITE":"1"]) { _,new in new }
        engine.standardInput=toEngine
        engine.standardOutput=fromEngine
        engine.standardError=FileHandle.nullDevice
        try engine.run()
        let output=fromEngine.fileHandleForReading
        DispatchQueue.global(qos:.userInitiated).async {
            var pending=Data()
            while true {
                let chunk=output.availableData
                if chunk.isEmpty { break }
                pending.append(chunk)
                while let pos=pending.firstIndex(of:10) {
                    let row=pending.prefix(upTo:pos)
                    if let msg=(try? JSONSerialization.jsonObject(with:row)) as? [String:Any] {
                        DispatchQueue.main.async {self.receive(msg)}
                    }
                    pending.removeSubrange(...pos)
                }
                if pending.count>5_000_000 {break}
            }
            self.engine.waitUntilExit()
            DispatchQueue.main.async {self.finished()}
        }
    }

    func post(_ object: [String:Any]) {
        guard engine.isRunning, var data=try? JSONSerialization.data(withJSONObject:object), data.count<8192 else {return}
        data.append(10)
        try? toEngine.fileHandleForWriting.write(contentsOf:data)
    }

    func userContentController(_ controller:WKUserContentController,didReceive msg:WKScriptMessage) {
        guard !quitting, msg.name=="drapo", msg.frameInfo.isMainFrame,
              msg.frameInfo.request.url?.standardizedFileURL==entry.standardizedFileURL,
              let body=msg.body as? [String:Any], let action=body["action"] as? String else {return}
        // Paths never come from JavaScript. Only the native picker supplies
        // the four files, and it passes them directly to the local reader.
        guard action != "import" else {return}
        if action == "pickActivity" {
            let picker=NSOpenPanel()
            picker.allowedContentTypes=[.png,.jpeg]
            picker.allowsMultipleSelection=true
            picker.canChooseDirectories=false
            picker.message="一次選擇活動列表、活動詳情、難度列表及出發確認，共四張 Sora 完整遊戲截圖。順序不限。"
            picker.prompt="在本機辨認"
            picker.beginSheetModal(for:window) { response in
                guard !self.quitting else {return}
                if response == .OK {
                    self.post(["action":"import","files":picker.urls.map{$0.path}])
                } else {
                    self.receive(["type":"cancelled"])
                }
            }
            return
        }
        post(body)
    }

    func webView(_ webView:WKWebView,decidePolicyFor action:WKNavigationAction,
                 decisionHandler:@escaping (WKNavigationActionPolicy)->Void) {
        let local=action.request.url?.standardizedFileURL==entry.standardizedFileURL
        decisionHandler(local && action.targetFrame?.isMainFrame==true ? .allow : .cancel)
    }

    func webViewWebContentProcessDidTerminate(_ webView:WKWebView) {
        // A renderer crash must also unwind any managed phone lease.
        if !quitting {NSApp.terminate(nil)}
    }

    func receive(_ msg:[String:Any]) {
        let kind=msg["type"] as? String
        if let task=msg["current"] as? [String:Any], task["mode"] as? String=="run",
           let phase=task["phase"] as? String, phase != "check" {
            needsPowerCheck=phase != "off"
        }
        if let summary=msg["summary"] as? [String:Any], summary["mode"] as? String=="run" {
            needsPowerCheck=summary["power"] as? String=="unknown"
        }
        if kind=="refreshed", let info=msg["device"] as? [String:Any], info["state"] as? String=="stopped" {
            needsPowerCheck=false
        }
        view.callAsyncJavaScript("window.drapo(message)", arguments:["message":msg], in:nil, in:.page) { result in
            guard self.test else {return}
            if case .failure=result {self.failTest("介面未能接收本機資料");return}
            if kind=="ready" {self.testWindow()}
            if kind=="end" {self.checkPreview(msg)}
        }
    }

    func windowShouldClose(_ sender:NSWindow)->Bool {
        if !quitting {NSApp.terminate(nil)}
        return false
    }

    func applicationShouldTerminate(_ sender:NSApplication)->NSApplication.TerminateReply {
        if ended || !engine.isRunning {return .terminateNow}
        if !quitting {
            quitting=true
            view.evaluateJavaScript("document.querySelector('dialog[open]')?.close();notice('正在結束控制程式，請等候關機核對。',true)")
            post(["action":"quit"])
            try? toEngine.fileHandleForWriting.close()
        }
        return .terminateLater
    }

    func finished() {
        ended=true
        if needsPowerCheck && !test {
            let alert=NSAlert()
            alert.messageText="未能核對雲手機關機"
            alert.informativeText="請立即在 Clousd 裝置頁核對手機狀態，以免持續計費。"
            alert.addButton(withTitle:"開啟裝置頁")
            alert.addButton(withTitle:"關閉")
            if alert.runModal() == .alertFirstButtonReturn {
                NSWorkspace.shared.open(URL(string:"https://clousd.com/app/devices.php")!)
            }
        }
        if quitting {
            NSApp.reply(toApplicationShouldTerminate:true)
        } else if test {
            failTest("本機程式提早結束")
        } else {
            view.evaluateJavaScript("window.drapo?.({type:'disconnected'})")
        }
    }

    func failTest(_ reason:String) {
        testFailed=true
        FileHandle.standardError.write(Data((reason+"\n").utf8))
        if !quitting {NSApp.terminate(nil)}
    }

    func snapshot(_ name:String,after:@escaping ()->Void) {
        DispatchQueue.main.asyncAfter(deadline:.now()+0.5) {
            let config=WKSnapshotConfiguration()
            config.snapshotWidth=NSNumber(value:Double(self.view.bounds.width))
            self.view.takeSnapshot(with:config) { image,_ in
                guard let data=image?.tiffRepresentation,let bitmap=NSBitmapImageRep(data:data),
                      let png=bitmap.representation(using:.png,properties:[:]) else {
                    self.failTest("無法核對視窗");return
                }
                do {
                    let dir=self.root.appendingPathComponent("private/dashboard")
                    try FileManager.default.createDirectory(at:dir,withIntermediateDirectories:true)
                    try png.write(to:dir.appendingPathComponent(name+".png"))
                    after()
                } catch {self.failTest("無法儲存介面測試結果")}
            }
        }
    }

    func testWindow() {
        snapshot("native") {
            self.view.evaluateJavaScript("""
                document.querySelector('[data-kind="event"]').click()
                document.querySelector('[data-count="3"]').click()
                document.querySelector('[data-sp="both"]').click()
                document.querySelector('#total').textContent
                """) { value,_ in
                    guard value as? String=="72 STP" else {self.failTest("未能核對體力總數");return}
                    self.snapshot("native-event") {
                        self.view.evaluateJavaScript("document.querySelector('[data-act=preview]').click()")
                    }
                }
        }
    }

    func checkPreview(_ msg:[String:Any]) {
        guard let data=msg["summary"] as? [String:Any], data["result"] as? String=="success",
              data["id"] as? String=="ranma-easy",data["mode"] as? String=="preview",
              data["sp"] as? String=="both", data["count"] as? Int==3 else {
            failTest("離線試跑未通過");return
        }
        verified=true
        print("WebKit · Python · offline event preview OK")
        NSApp.terminate(nil)
    }
}

signal(SIGPIPE,SIG_IGN)
let application=NSApplication.shared
let controller=Drapo()
application.delegate=controller
application.setActivationPolicy(controller.test ? .accessory : .regular)
application.run()
if controller.test && (!controller.verified || controller.testFailed) {exit(1)}
