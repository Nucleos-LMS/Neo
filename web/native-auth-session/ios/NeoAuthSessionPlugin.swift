import Foundation
import AuthenticationServices
import Capacitor

/// Provider sign-in in the system auth sheet (Apple M1b).
///
/// Google refuses OAuth inside an embedded WKWebView, and the Capacitor shell
/// sends off-host pages to Safari-the-app, whose cookies the app never sees.
/// ASWebAuthenticationSession is Apple's answer: a system sheet that shares
/// Safari's sign-in state (so an existing Google / Microsoft session is reused),
/// that the page inside cannot script, and whose callback URL is delivered to
/// THIS app only (the custom scheme is never routed through the OS, so another
/// app registering neo:// cannot intercept it).
///
/// JS: start({ url, callbackScheme, ephemeral? }) -> { url: <callback URL> }.
/// The web side (src/native/nativeAuth.ts) turns the callback's one-time code
/// into a session in the app's WebView (neo/web/native_auth.py).
@objc(NeoAuthSessionPlugin)
public class NeoAuthSessionPlugin: CAPPlugin, CAPBridgedPlugin, ASWebAuthenticationPresentationContextProviding {
    public let identifier = "NeoAuthSessionPlugin"
    public let jsName = "NeoAuthSession"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "start", returnType: CAPPluginReturnPromise)
    ]

    /// Held so the session is not deallocated while the sheet is up.
    private var session: ASWebAuthenticationSession?

    @objc func start(_ call: CAPPluginCall) {
        guard let raw = call.getString("url"), let url = URL(string: raw),
              url.scheme?.lowercased() == "https" else {
            call.reject("url must be an https URL", "bad_url")
            return
        }
        let scheme = call.getString("callbackScheme") ?? "neo"
        guard !scheme.isEmpty, scheme.range(of: "^[a-z][a-z0-9+.-]*$", options: .regularExpression) != nil else {
            call.reject("bad callbackScheme", "bad_scheme")
            return
        }
        let ephemeral = call.getBool("ephemeral") ?? false
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            if self.session != nil {
                call.reject("a sign-in is already in progress", "busy")
                return
            }
            let s = ASWebAuthenticationSession(url: url, callbackURLScheme: scheme) { [weak self] callbackURL, error in
                self?.session = nil
                if let cb = callbackURL {
                    call.resolve(["url": cb.absoluteString])
                    return
                }
                if let e = error as? ASWebAuthenticationSessionError, e.code == .canceledLogin {
                    call.reject("sign-in canceled", "canceled")
                    return
                }
                call.reject(error?.localizedDescription ?? "auth session failed", "failed")
            }
            s.presentationContextProvider = self
            s.prefersEphemeralWebBrowserSession = ephemeral
            self.session = s
            if !s.start() {
                self.session = nil
                call.reject("could not start the auth session", "failed")
            }
        }
    }

    public func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        return bridge?.viewController?.view.window ?? ASPresentationAnchor()
    }
}
