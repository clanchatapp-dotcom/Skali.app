// Screenshot / screen-record protection.
// On native Android this calls the PrivacyScreen plugin (FLAG_SECURE, OS-enforced).
// On web/iOS there is no OS-level equivalent, so these are no-ops and the UI shows
// an honest banner instead.
import { registerPlugin, Capacitor } from '@capacitor/core'

interface PrivacyScreenPlugin {
  enable(): Promise<void>
  disable(): Promise<void>
}

const Plugin = registerPlugin<PrivacyScreenPlugin>('PrivacyScreen')

export const isNativeAndroid = () => Capacitor.getPlatform() === 'android'

export const isNativeIOS = () => Capacitor.getPlatform() === 'ios'

// Screenshot blocking is enforced on native Android (FLAG_SECURE) and iOS (secure layer).
export const screenshotProtectionAvailable = () => isNativeAndroid() || isNativeIOS()

export async function secureOn() {
  if (!screenshotProtectionAvailable()) return
  try { await Plugin.enable() } catch { /* plugin missing on this build — ignore */ }
}

export async function secureOff() {
  if (!screenshotProtectionAvailable()) return
  try { await Plugin.disable() } catch { /* ignore */ }
}
