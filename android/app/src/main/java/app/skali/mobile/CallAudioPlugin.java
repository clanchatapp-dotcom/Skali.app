package app.skali.mobile;

import android.app.Activity;
import android.app.NotificationManager;
import android.content.Context;
import android.content.Intent;
import android.media.AudioAttributes;
import android.media.AudioDeviceInfo;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.net.Uri;
import android.os.Build;
import android.os.PowerManager;
import android.provider.Settings;

import androidx.core.content.ContextCompat;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

/**
 * CallAudio — routes call audio through the Android voice-communication stream
 * instead of the media stream.
 *
 * The LiveKit web SDK renders remote audio inside the WebView, which by default
 * uses STREAM_MUSIC. That means the hardware volume rocker adjusts "Media"
 * while a call is in progress, and calls play through the loud speaker even
 * when the user expected earpiece routing.
 *
 * On startCall() we:
 *   - Remember the previous audio mode + speakerphone state
 *   - Request transient voice-communication audio focus
 *   - Switch the system into MODE_IN_COMMUNICATION so the volume rocker
 *     controls the in-call stream and routing follows telephony rules
 *
 * On endCall() we abandon focus and restore the previous mode / speakerphone
 * state so the rest of the app (media playback, notifications) is unaffected.
 *
 * setSpeakerOn(boolean) toggles the loud speaker while the call is active.
 */
@CapacitorPlugin(name = "CallAudio")
public class CallAudioPlugin extends Plugin {

    private static final String TAG = "CallAudio";

    private AudioManager audioManager;
    private AudioFocusRequest focusRequest;

    private int previousMode = AudioManager.MODE_NORMAL;
    private boolean previousSpeakerOn = false;
    private boolean active = false;
    private boolean audioOnly = false;
    private PowerManager.WakeLock proximityLock;

    // Answer tapped on the native ringing screen: hand the call to the web app.
    private static CallAudioPlugin instance;
    private static JSObject pendingCall;

    @Override
    public void load() { instance = this; }

    public static void deliverAccept(String room, String peer, String media) {
        JSObject o = new JSObject();
        o.put("room", room);
        o.put("peer", peer);
        o.put("media", media);
        pendingCall = o;
        if (instance != null) instance.notifyListeners("callAccepted", o, true);
    }

    @PluginMethod
    public void getPendingCall(final PluginCall call) {
        JSObject r = new JSObject();
        if (pendingCall != null) r.put("call", pendingCall);
        pendingCall = null;
        call.resolve(r);
    }

    // Android 14+: incoming calls only light up the lock screen with the full-screen permission.
    @PluginMethod
    public void canShowFullScreen(final PluginCall call) {
        boolean ok = true;
        if (Build.VERSION.SDK_INT >= 34) {
            NotificationManager nm = (NotificationManager) getContext().getSystemService(Context.NOTIFICATION_SERVICE);
            ok = nm == null || nm.canUseFullScreenIntent();
        }
        JSObject r = new JSObject();
        r.put("allowed", ok);
        call.resolve(r);
    }

    @PluginMethod
    public void openFullScreenSettings(final PluginCall call) {
        try {
            Intent i = Build.VERSION.SDK_INT >= 34
                    ? new Intent(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT, Uri.parse("package:" + getContext().getPackageName()))
                    : new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, getContext().getPackageName());
            i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            getContext().startActivity(i);
        } catch (Exception ignored) { }
        call.resolve();
    }

    // Voice calls: screen goes dark when the phone is held to the ear.
    private void setProximity(boolean on) {
        try {
            if (on) {
                if (proximityLock == null) {
                    PowerManager pm = (PowerManager) getContext().getSystemService(Context.POWER_SERVICE);
                    if (pm == null || !pm.isWakeLockLevelSupported(PowerManager.PROXIMITY_SCREEN_OFF_WAKE_LOCK)) return;
                    proximityLock = pm.newWakeLock(PowerManager.PROXIMITY_SCREEN_OFF_WAKE_LOCK, "skali:proximity");
                }
                if (!proximityLock.isHeld()) proximityLock.acquire(4 * 60 * 60 * 1000L);
            } else if (proximityLock != null && proximityLock.isHeld()) {
                proximityLock.release();
            }
        } catch (Exception ignored) { }
    }

    // Keeps the call alive with the screen off / app in the background, and lets it show over the lock screen.
    private void setCallRunning(boolean on) {
        Context ctx = getContext();
        try {
            Intent svc = new Intent(ctx, CallService.class);
            if (on) ContextCompat.startForegroundService(ctx, svc);
            else ctx.stopService(svc);
        } catch (Exception ignored) { }
        Activity act = getActivity();
        if (act != null && Build.VERSION.SDK_INT >= 27) act.runOnUiThread(() -> {
            act.setShowWhenLocked(on);
            act.setTurnScreenOn(on);
        });
    }

    private AudioManager am() {
        if (audioManager == null && getContext() != null) {
            audioManager = (AudioManager) getContext()
                    .getSystemService(Context.AUDIO_SERVICE);
        }
        return audioManager;
    }

    @PluginMethod
    public void startCall(final PluginCall call) {
        try {
            final AudioManager manager = am();
            if (manager == null) {
                call.reject("AudioManager unavailable");
                return;
            }

            if (!active) {
                previousMode = manager.getMode();
                previousSpeakerOn = manager.isSpeakerphoneOn();
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                AudioAttributes attrs = new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build();

                focusRequest = new AudioFocusRequest
                        .Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT)
                        .setAudioAttributes(attrs)
                        .setAcceptsDelayedFocusGain(false)
                        .setWillPauseWhenDucked(false)
                        .setOnAudioFocusChangeListener(focusChange -> {
                            /* We don't need to react to transient focus loss;
                             * LiveKit's own audio session handles ducking. */
                        })
                        .build();

                manager.requestAudioFocus(focusRequest);
            } else {
                //noinspection deprecation
                manager.requestAudioFocus(
                        null,
                        AudioManager.STREAM_VOICE_CALL,
                        AudioManager.AUDIOFOCUS_GAIN_TRANSIENT);
            }

            manager.setMode(AudioManager.MODE_IN_COMMUNICATION);
            audioOnly = "audio".equals(call.getString("media", "video"));
            setProximity(audioOnly);
            setCallRunning(true);
            // Volume buttons control the call volume, not media.
            Activity act = getActivity();
            if (act != null) act.runOnUiThread(() -> act.setVolumeControlStream(AudioManager.STREAM_VOICE_CALL));
            active = true;
            call.resolve();
        } catch (Exception e) {
            call.reject("startCall failed: " + e.getMessage(), e);
        }
    }

    @PluginMethod
    public void endCall(final PluginCall call) {
        try {
            setProximity(false);
            setCallRunning(false);
            final AudioManager manager = am();
            if (manager == null) {
                call.resolve();
                return;
            }

            try {
                if (Build.VERSION.SDK_INT >= 31) manager.clearCommunicationDevice();
                manager.setSpeakerphoneOn(previousSpeakerOn);
            } catch (Exception ignored) { /* not fatal */ }
            Activity act = getActivity();
            if (act != null) act.runOnUiThread(() -> act.setVolumeControlStream(AudioManager.USE_DEFAULT_STREAM_TYPE));

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                if (focusRequest != null) {
                    manager.abandonAudioFocusRequest(focusRequest);
                    focusRequest = null;
                }
            } else {
                //noinspection deprecation
                manager.abandonAudioFocus(null);
            }

            int restore = (previousMode == AudioManager.MODE_INVALID)
                    ? AudioManager.MODE_NORMAL
                    : previousMode;
            manager.setMode(restore);

            active = false;
            call.resolve();
        } catch (Exception e) {
            call.reject("endCall failed: " + e.getMessage(), e);
        }
    }

    @PluginMethod
    public void setSpeakerOn(final PluginCall call) {
        try {
            Boolean on = call.getBoolean("on", Boolean.TRUE);
            final AudioManager manager = am();
            if (manager == null) {
                call.reject("AudioManager unavailable");
                return;
            }
            boolean speaker = on != null && on;
            setProximity(audioOnly && !speaker);
            if (Build.VERSION.SDK_INT >= 31) {
                // Android 12+: pick the speaker or earpiece as the call output device.
                int want = speaker ? AudioDeviceInfo.TYPE_BUILTIN_SPEAKER : AudioDeviceInfo.TYPE_BUILTIN_EARPIECE;
                for (AudioDeviceInfo d : manager.getAvailableCommunicationDevices()) {
                    if (d.getType() == want) { manager.setCommunicationDevice(d); break; }
                }
            } else {
                manager.setSpeakerphoneOn(speaker);
            }
            call.resolve();
        } catch (Exception e) {
            call.reject("setSpeakerOn failed: " + e.getMessage(), e);
        }
    }

    @PluginMethod
    public void stopRinging(final PluginCall call) {
        CallMessagingService.stopRinging(getContext());
        call.resolve();
    }
}
