// In-call audio routing.
//
// The LiveKit web SDK plays remote audio inside the WebView, which defaults to
// Android's STREAM_MUSIC. That makes the volume rocker control "Media" during
// a call and forces loud-speaker routing. On native Android we bridge to the
// CallAudio plugin, which flips the system into MODE_IN_COMMUNICATION and
// requests voice-communication audio focus. On web / iOS these are no-ops.
import { registerPlugin, Capacitor } from '@capacitor/core'

interface CallAudioPlugin {
  startCall(options: { media: string }): Promise<void>
  endCall(): Promise<void>
  setSpeakerOn(options: { on: boolean }): Promise<void>
  stopRinging(): Promise<void>
}

const Plugin = registerPlugin<CallAudioPlugin>('CallAudio')
// iPhone: CallKit bridge (phone-style call screen, screen-off near the ear).
const IOSCalls = registerPlugin<{ startCall(o: { media: string }): Promise<void>; endCall(o: { room: string }): Promise<void> }>('CallKit')
const isNativeIOS = () => Capacitor.getPlatform() === 'ios'

export const isNativeAndroid = () => Capacitor.getPlatform() === 'android'

export async function startCallAudio(media: string = 'video') {
  if (isNativeIOS()) { try { await IOSCalls.startCall({ media }) } catch { /* older build */ } return }
  if (!isNativeAndroid()) return
  try { await Plugin.startCall({ media }) } catch { /* plugin missing on this build — ignore */ }
}

export async function endCallAudio(room = '') {
  if (isNativeIOS()) { try { await IOSCalls.endCall({ room }) } catch { /* older build */ } return }
  if (!isNativeAndroid()) return
  try { await Plugin.endCall() } catch { /* ignore */ }
}

export async function setCallSpeakerOn(on: boolean) {
  if (!isNativeAndroid()) return
  try { await Plugin.setSpeakerOn({ on }) } catch { /* ignore */ }
}

// Clears the native ringing call notification (it rings on the phone's ringer volume).
export async function stopRinging() {
  if (!isNativeAndroid()) return
  try { await Plugin.stopRinging() } catch { /* ignore */ }
}
