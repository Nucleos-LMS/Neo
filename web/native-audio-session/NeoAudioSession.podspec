require 'json'

package = JSON.parse(File.read(File.join(__dir__, 'package.json')))

# Pod name MUST equal Capacitor's fixName('neo-audio-session') ==
# 'NeoAudioSession': that is the pod the CLI writes into ios/App/Podfile.
Pod::Spec.new do |s|
  s.name = 'NeoAudioSession'
  s.version = package['version']
  s.summary = package['description']
  s.license = package['license']
  s.homepage = ENV.fetch('NEO_PUBLIC_BASE_URL', 'https://example.invalid')
  s.author = 'Neo'
  s.source = { path: '.' }  # local pod: consumed by path, never fetched
  s.source_files = 'ios/**/*.{swift,h,m}'
  s.ios.deployment_target = '13.0'
  s.dependency 'Capacitor'
  s.swift_version = '5.1'
end
