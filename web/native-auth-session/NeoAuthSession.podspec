require 'json'

package = JSON.parse(File.read(File.join(__dir__, 'package.json')))

# Deployment target 13.0 like NeoAudioSession: `cap add ios` writes a 13.0
# Podfile and scripts/ios-configure.sh only raises it AFTER pod install, so a
# higher pod minimum fails the first sync (caught on the simulator, M1b).
# ASWebAuthenticationSession + prefersEphemeralWebBrowserSession need iOS 13.
# Pod name MUST equal Capacitor's fixName('neo-auth-session') ==
# 'NeoAuthSession': that is the pod the CLI writes into ios/App/Podfile.
Pod::Spec.new do |s|
  s.name = 'NeoAuthSession'
  s.version = package['version']
  s.summary = package['description']
  s.license = package['license']
  s.homepage = ENV.fetch('NEO_PUBLIC_BASE_URL', 'https://example.invalid')
  s.author = 'Neo'
  s.source = { path: '.' }  # local pod: consumed by path, never fetched
  s.source_files = 'ios/**/*.{swift,h,m}'
  s.ios.deployment_target = '13.0'
  s.dependency 'Capacitor'
  s.frameworks = 'AuthenticationServices'
  s.swift_version = '5.1'
end
