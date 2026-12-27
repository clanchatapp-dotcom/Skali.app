import UIKit
import Capacitor
import FirebaseCore
import FirebaseMessaging
import GoogleSignIn
import UserNotifications
import CallKit
import PushKit
import AVFoundation

@UIApplicationMain
class AppDelegate: UIResponder, UIApplicationDelegate {

    var window: UIWindow?

    func application(_ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        // CI drops GoogleService-Info.plist into public/; without it push stays off instead of crashing.
        if let path = Bundle.main.path(forResource: "GoogleService-Info", ofType: "plist", inDirectory: "public"),
           let options = FirebaseOptions(contentsOfFile: path) {
            FirebaseApp.configure(options: options)
        }
        // Phone-style incoming calls (CallKit) woken by VoIP pushes, even when the app is closed.
        CallManager.shared.start()
        return true
    }

    // Hand the backend an FCM token (it sends through Firebase), not the raw APNs token.
    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        guard FirebaseApp.app() != nil else {
            NotificationCenter.default.post(name: .capacitorDidFailToRegisterForRemoteNotifications, object: NSError(domain: "Skali", code: 1, userInfo: [NSLocalizedDescriptionKey: "Firebase is not configured"]))
            return
        }
        Messaging.messaging().apnsToken = deviceToken
        Messaging.messaging().token { token, error in
            if let error = error {
                NotificationCenter.default.post(name: .capacitorDidFailToRegisterForRemoteNotifications, object: error)
            } else if let token = token {
                NotificationCenter.default.post(name: .capacitorDidRegisterForRemoteNotifications, object: token)
            }
        }
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        NotificationCenter.default.post(name: .capacitorDidFailToRegisterForRemoteNotifications, object: error)
    }

    func applicationWillResignActive(_ application: UIApplication) {
        // Sent when the application is about to move from active to inactive state. This can occur for certain types of temporary interruptions (such as an incoming phone call or SMS message) or when the user quits the application and it begins the transition to the background state.
        // Use this method to pause ongoing tasks, disable timers, and invalidate graphics rendering callbacks. Games should use this method to pause the game.
    }

    func applicationDidEnterBackground(_ application: UIApplication) {
        // Use this method to release shared resources, save user data, invalidate timers, and store enough application state information to restore your application to its current state in case it is terminated later.
        // If your application supports background execution, this method is called instead of applicationWillTerminate: when the user quits.
    }

    func applicationWillEnterForeground(_ application: UIApplication) {
        // Called as part of the transition from the background to the active state; here you can undo many of the changes made on entering the background.
    }

    func applicationDidBecomeActive(_ application: UIApplication) {
        // Opening Skali clears the red app-icon badge; the next push sets the fresh unread count.
        if #available(iOS 16.0, *) {
            UNUserNotificationCenter.current().setBadgeCount(0)
        } else {
            application.applicationIconBadgeNumber = 0
        }
    }

    func applicationWillTerminate(_ application: UIApplication) {
        // Called when the application is about to terminate. Save data if appropriate. See also applicationDidEnterBackground:.
    }

    func application(_ app: UIApplication, open url: URL, options: [UIApplication.OpenURLOptionsKey: Any] = [:]) -> Bool {
        // Called when the app was launched with a url. Feel free to add additional processing here,
        // but if you want the App API to support tracking app url opens, make sure to keep this call
        if GIDSignIn.sharedInstance.handle(url) {
            return true  // Google sign-in callback
        }
        return ApplicationDelegateProxy.shared.application(app, open: url, options: options)
    }

    func application(_ application: UIApplication, continue userActivity: NSUserActivity, restorationHandler: @escaping ([UIUserActivityRestoring]?) -> Void) -> Bool {
        // Called when the app was launched with an activity, including Universal Links.
        // Feel free to add additional processing here, but if you want the App API to support
        // tracking app url opens, make sure to keep this call
        return ApplicationDelegateProxy.shared.application(application, continue: userActivity, restorationHandler: restorationHandler)
    }

}

// Loads the app's own native plugins into the Capacitor bridge.
class MainViewController: CAPBridgeViewController {
    override open func capacitorDidLoad() {
        bridge?.registerPluginInstance(PrivacyScreenPlugin())
        bridge?.registerPluginInstance(CallKitPlugin())
    }
}

// Blocks screenshots and screen recordings on iOS: the web view is drawn inside a secure
// text-field layer, which iOS blanks out in screenshots, recordings and mirroring.
@objc(PrivacyScreenPlugin)
public class PrivacyScreenPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "PrivacyScreenPlugin"
    public let jsName = "PrivacyScreen"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "enable", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "disable", returnType: CAPPluginReturnPromise)
    ]
    private var field: UITextField?

    private func secureField() -> UITextField? {
        if let f = field { return f }
        guard let wv = bridge?.webView, let host = wv.layer.superlayer else { return nil }
        let f = UITextField(frame: wv.frame)
        f.isUserInteractionEnabled = false
        f.backgroundColor = .clear
        f.isSecureTextEntry = false
        f.layoutIfNeeded()
        host.addSublayer(f.layer)
        let canvas = f.layer.sublayers?.first
        guard let c = canvas else { f.layer.removeFromSuperlayer(); return nil }
        c.addSublayer(wv.layer)
        field = f
        return f
    }

    @objc func enable(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            self.secureField()?.isSecureTextEntry = true
            call.resolve()
        }
    }

    @objc func disable(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            self.field?.isSecureTextEntry = false
            call.resolve()
        }
    }
}

// MARK: - Phone-style calls (CallKit + VoIP push)

final class CallManager: NSObject, PKPushRegistryDelegate, CXProviderDelegate {
    static let shared = CallManager()

    struct CallInfo { let room: String; let peer: String; let media: String; var answered: Bool }

    private var registry: PKPushRegistry?
    private let controller = CXCallController()
    private lazy var provider: CXProvider = {
        let cfg = CXProviderConfiguration()
        cfg.supportsVideo = true
        cfg.maximumCallGroups = 1
        cfg.maximumCallsPerCallGroup = 1
        cfg.supportedHandleTypes = [.generic]
        cfg.includesCallsInRecents = true
        let p = CXProvider(configuration: cfg)
        p.setDelegate(self, queue: nil)
        return p
    }()

    private(set) var voipToken: String?
    private var calls: [UUID: CallInfo] = [:]
    var pendingAccept: [String: String]?
    weak var plugin: CallKitPlugin?

    func start() {
        _ = provider
        let r = PKPushRegistry(queue: .main)
        r.delegate = self
        r.desiredPushTypes = [.voIP]
        registry = r
    }

    // MARK: PushKit
    func pushRegistry(_ registry: PKPushRegistry, didUpdate pushCredentials: PKPushCredentials, for type: PKPushType) {
        voipToken = pushCredentials.token.map { String(format: "%02x", $0) }.joined()
        plugin?.emit("voipToken", ["token": voipToken ?? ""])
    }

    func pushRegistry(_ registry: PKPushRegistry, didReceiveIncomingPushWith payload: PKPushPayload, for type: PKPushType, completion: @escaping () -> Void) {
        let d = payload.dictionaryPayload
        let kind = d["type"] as? String ?? ""
        let uuid = UUID(uuidString: d["uuid"] as? String ?? "") ?? UUID()
        if kind == "call_cancelled" {
            if calls[uuid] != nil {
                provider.reportCall(with: uuid, endedAt: nil, reason: .remoteEnded)
                calls[uuid] = nil
                completion()
            } else {
                // iOS requires every VoIP push to report a call; end it straight away.
                let u = CXCallUpdate()
                provider.reportNewIncomingCall(with: uuid, update: u) { _ in
                    self.provider.reportCall(with: uuid, endedAt: nil, reason: .remoteEnded)
                    completion()
                }
            }
            return
        }
        let media = d["media"] as? String ?? "audio"
        let info = CallInfo(room: d["room"] as? String ?? "", peer: d["from_handle"] as? String ?? "", media: media, answered: false)
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: info.peer)
        update.localizedCallerName = (d["from_name"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? info.peer
        update.hasVideo = media == "video"
        update.supportsHolding = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsDTMF = false
        calls[uuid] = info
        provider.reportNewIncomingCall(with: uuid, update: update) { error in
            if error != nil { self.calls[uuid] = nil }
            completion()
        }
    }

    // MARK: CallKit
    func providerDidReset(_ provider: CXProvider) { calls.removeAll() }

    func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        guard var info = calls[action.callUUID] else { action.fail(); return }
        info.answered = true
        calls[action.callUUID] = info
        let detail = ["room": info.room, "peer": info.peer, "media": info.media]
        pendingAccept = detail
        plugin?.emit("callAccepted", detail)
        action.fulfill()
    }

    func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        if let info = calls.removeValue(forKey: action.callUUID) {
            if info.answered {
                plugin?.emit("callEnded", ["room": info.room])
            } else {
                decline(info)
            }
        }
        action.fulfill()
    }

    func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        if let info = calls[action.callUUID] { plugin?.emit("muteChanged", ["room": info.room, "muted": action.isMuted]) }
        action.fulfill()
    }

    func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {}
    func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {}

    func hasCall(room: String) -> Bool { calls.values.contains { $0.room == room } }

    // The app hung up: close the iPhone call screen too.
    func endFromApp(room: String) {
        for (uuid, info) in calls where room.isEmpty || info.room == room {
            calls[uuid] = nil
            controller.request(CXTransaction(action: CXEndCallAction(call: uuid))) { _ in }
        }
    }

    // Declined from the iPhone call screen while the app may be closed: tell the caller.
    private func decline(_ info: CallInfo) {
        let defaults = UserDefaults.standard
        guard let base = defaults.string(forKey: "skali_call_prefs.api_base_url") ?? defaults.string(forKey: "CapacitorStorage.api_base_url"),
              let token = defaults.string(forKey: "skali_call_prefs.auth_token") ?? defaults.string(forKey: "CapacitorStorage.auth_token"),
              let url = URL(string: base.trimmingCharacters(in: CharacterSet(charactersIn: "/")) + "/api/call/decline") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["peer": info.peer, "room": info.room])
        URLSession.shared.dataTask(with: req).resume()
    }
}

@objc(CallKitPlugin)
public class CallKitPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "CallKitPlugin"
    public let jsName = "CallKit"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "register", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "getPendingCall", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "hasCall", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "startCall", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "endCall", returnType: CAPPluginReturnPromise)
    ]

    override public func load() { CallManager.shared.plugin = self }

    func emit(_ event: String, _ data: [String: Any]) {
        DispatchQueue.main.async { self.notifyListeners(event, data: data, retainUntilConsumed: true) }
    }

    @objc func register(_ call: CAPPluginCall) {
        call.resolve(["token": CallManager.shared.voipToken ?? ""])
    }

    @objc func hasCall(_ call: CAPPluginCall) {
        let room = call.getString("room") ?? ""
        DispatchQueue.main.async { call.resolve(["has": CallManager.shared.hasCall(room: room)]) }
    }

    @objc func getPendingCall(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            let p = CallManager.shared.pendingAccept
            CallManager.shared.pendingAccept = nil
            call.resolve(p.map { ["call": $0] } ?? [:])
        }
    }

    // Voice calls: screen turns off when the phone is held to the ear.
    @objc func startCall(_ call: CAPPluginCall) {
        let audio = call.getString("media") == "audio"
        DispatchQueue.main.async {
            UIDevice.current.isProximityMonitoringEnabled = audio
            UIApplication.shared.isIdleTimerDisabled = true
            call.resolve()
        }
    }

    @objc func endCall(_ call: CAPPluginCall) {
        let room = call.getString("room") ?? ""
        DispatchQueue.main.async {
            UIDevice.current.isProximityMonitoringEnabled = false
            UIApplication.shared.isIdleTimerDisabled = false
            CallManager.shared.endFromApp(room: room)
            CallManager.shared.pendingAccept = nil
            call.resolve()
        }
    }
}
