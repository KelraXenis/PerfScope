package com.perfscope.agent;

import android.content.ClipData;
import android.hardware.display.VirtualDisplay;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Build;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Base64;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.Surface;

import java.io.BufferedOutputStream;
import java.io.BufferedReader;
import java.io.DataOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * PerfScope On-Device Low-Latency Agent (Zero-root, Android 10-17).
 *
 * Runs via:
 *   CLASSPATH=/data/local/tmp/perfscope-agent.dex app_process / com.perfscope.agent.Main [shortSide] [bitrate] [maxFps]
 *
 * Protocol over LocalAbstractSocket("perfscope_agent"):
 *   Device -> PC (16-byte big-endian header + payload):
 *     byte  magic   = 0x50 ('P')
 *     byte  type    = 0:META(json), 1:CONFIG(SPS/PPS), 2:KEYFRAME, 3:DELTA, 4:ERROR(text)
 *     byte  flags   = bit0:landscape, bits1..2:rotation(0..3)
 *     byte  resv    = 0
 *     u16   width   (video coded width)
 *     u16   height  (video coded height)
 *     u16   physW   (current logical display width in current orientation)
 *     u16   physH   (current logical display height in current orientation)
 *     u32   len     (payload byte length)
 *
 *   PC -> Device (newline-terminated ASCII commands):
 *     D <x> <y>         Touch ACTION_DOWN (logical display px)
 *     M <x> <y>         Touch ACTION_MOVE
 *     U <x> <y>         Touch ACTION_UP
 *     C <x> <y>         Touch ACTION_CANCEL (aborts accidental down on L+R chord)
 *     S <x> <y> <dy>    Vertical scroll at (x, y)
 *     K <keycode>       Key press (DOWN + UP)
 *     KD <keycode>      Key DOWN
 *     KU <keycode>      Key UP
 *     T <base64_utf8>   Set clipboard & paste (supports Chinese/UTF-8)
 *     V <short> <bps> <fps>  Reconfigure video encoder live
 *     R                 Request sync keyframe / check rotation
 */
public final class Main {

    private static final String SOCKET_NAME = "perfscope_agent";

    private static final byte MAGIC = 0x50;
    private static final byte PKT_META = 0;
    private static final byte PKT_CONFIG = 1;
    private static final byte PKT_KEY = 2;
    private static final byte PKT_DELTA = 3;
    private static final byte PKT_ERROR = 4;

    private static volatile int targetShortSide = 540;
    private static volatile int targetBitrate = 4_000_000;
    private static volatile int targetMaxFps = 60;
    private static volatile boolean enableVideo = true;

    public static void main(String[] args) {
        if (args.length >= 1) targetShortSide = parseInt(args[0], 540);
        if (args.length >= 2) targetBitrate = parseInt(args[1], 4_000_000);
        if (args.length >= 3) targetMaxFps = parseInt(args[2], 60);
        if (args.length >= 4) enableVideo = !"0".equals(args[3]);

        if (Looper.getMainLooper() == null) {
            try {
                Looper.prepareMainLooper();
            } catch (Throwable ignored) {
            }
        }

        DisplayHelper displayHelper = new DisplayHelper();
        InputHelper inputHelper = new InputHelper();
        ClipboardHelper clipboardHelper = new ClipboardHelper();

        System.out.println("PERFSCOPE_AGENT_READY");
        System.out.flush();

        try (LocalServerSocket server = new LocalServerSocket(SOCKET_NAME)) {
            while (true) {
                LocalSocket client = server.accept();
                handleClient(client, displayHelper, inputHelper, clipboardHelper);
            }
        } catch (Throwable t) {
            System.err.println("AGENT_FATAL: " + t);
            t.printStackTrace(System.err);
        }
    }

    private static void handleClient(
            LocalSocket socket,
            DisplayHelper displayHelper,
            InputHelper inputHelper,
            ClipboardHelper clipboardHelper
    ) {
        final AtomicBoolean alive = new AtomicBoolean(true);
        final AtomicBoolean reconfigRequested = new AtomicBoolean(false);
        final AtomicBoolean syncFrameRequested = new AtomicBoolean(false);
        final Object writeLock = new Object();

        try {
            socket.setSendBufferSize(256 * 1024);
            final DataOutputStream out = new DataOutputStream(new BufferedOutputStream(socket.getOutputStream(), 65536));
            final BufferedReader in = new BufferedReader(new InputStreamReader(socket.getInputStream(), StandardCharsets.UTF_8));

            // Start video streaming thread
            Thread videoThread = new Thread(new Runnable() {
                @Override
                public void run() {
                    if (!enableVideo) {
                        DisplayInfoState di = displayHelper.getDisplayInfo();
                        sendMeta(out, writeLock, 0, 0, di, false, "touch_only");
                        return;
                    }
                    runVideoLoop(alive, reconfigRequested, syncFrameRequested, out, writeLock, displayHelper);
                }
            }, "perfscope-video");
            videoThread.setDaemon(true);
            videoThread.start();

            // Control command loop on current thread
            String line;
            while (alive.get() && (line = in.readLine()) != null) {
                line = line.trim();
                if (line.isEmpty()) continue;
                try {
                    processCommand(line, inputHelper, clipboardHelper, reconfigRequested, syncFrameRequested);
                } catch (Throwable cmdErr) {
                    System.err.println("CMD_ERR [" + line + "]: " + cmdErr);
                }
            }
        } catch (Throwable t) {
            System.err.println("CLIENT_END: " + t);
        } finally {
            alive.set(false);
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }
    }

    private static void processCommand(
            String line,
            InputHelper inputHelper,
            ClipboardHelper clipboardHelper,
            AtomicBoolean reconfigRequested,
            AtomicBoolean syncFrameRequested
    ) {
        String[] parts = line.split(" ");
        String op = parts[0];
        switch (op) {
            case "D":
                if (parts.length >= 3) {
                    inputHelper.injectTouch(MotionEvent.ACTION_DOWN, Float.parseFloat(parts[1]), Float.parseFloat(parts[2]));
                }
                break;
            case "M":
                if (parts.length >= 3) {
                    inputHelper.injectTouch(MotionEvent.ACTION_MOVE, Float.parseFloat(parts[1]), Float.parseFloat(parts[2]));
                }
                break;
            case "U":
                if (parts.length >= 3) {
                    inputHelper.injectTouch(MotionEvent.ACTION_UP, Float.parseFloat(parts[1]), Float.parseFloat(parts[2]));
                }
                break;
            case "C":
                if (parts.length >= 3) {
                    inputHelper.injectTouch(MotionEvent.ACTION_CANCEL, Float.parseFloat(parts[1]), Float.parseFloat(parts[2]));
                }
                break;
            case "S":
                if (parts.length >= 4) {
                    inputHelper.injectScroll(
                            Float.parseFloat(parts[1]),
                            Float.parseFloat(parts[2]),
                            Float.parseFloat(parts[3])
                    );
                }
                break;
            case "K":
                if (parts.length >= 2) {
                    int code = Integer.parseInt(parts[1]);
                    inputHelper.injectKey(code, true);
                    inputHelper.injectKey(code, false);
                }
                break;
            case "KD":
                if (parts.length >= 2) {
                    inputHelper.injectKey(Integer.parseInt(parts[1]), true);
                }
                break;
            case "KU":
                if (parts.length >= 2) {
                    inputHelper.injectKey(Integer.parseInt(parts[1]), false);
                }
                break;
            case "T":
                if (parts.length >= 2) {
                    byte[] raw = Base64.decode(parts[1], Base64.DEFAULT);
                    String text = new String(raw, StandardCharsets.UTF_8);
                    boolean pasted = clipboardHelper.setText(text);
                    if (pasted) {
                        inputHelper.injectKey(KeyEvent.KEYCODE_PASTE, true);
                        inputHelper.injectKey(KeyEvent.KEYCODE_PASTE, false);
                    } else {
                        inputHelper.injectAsciiFallback(text);
                    }
                }
                break;
            case "V":
                if (parts.length >= 4) {
                    targetShortSide = Math.max(240, Math.min(2400, Integer.parseInt(parts[1])));
                    targetBitrate = Math.max(500_000, Math.min(30_000_000, Integer.parseInt(parts[2])));
                    targetMaxFps = Math.max(15, Math.min(120, Integer.parseInt(parts[3])));
                    reconfigRequested.set(true);
                }
                break;
            case "R":
                reconfigRequested.set(true);
                break;
            case "F":
                syncFrameRequested.set(true);
                break;
            default:
                break;
        }
    }

    private static void runVideoLoop(
            AtomicBoolean alive,
            AtomicBoolean reconfigRequested,
            AtomicBoolean syncFrameRequested,
            DataOutputStream out,
            Object writeLock,
            DisplayHelper displayHelper
    ) {
        int consecutiveFail = 0;

        while (alive.get()) {
            DisplayInfoState di = displayHelper.getDisplayInfo();
            int effShort = targetShortSide;
            if (consecutiveFail == 1 && effShort > 1440) effShort = 1440;
            else if (consecutiveFail >= 2 && effShort > 1080) effShort = 1080;
            int[] encSize = computeAlignedSize(di.width, di.height, effShort);
            int encW = encSize[0];
            int encH = encSize[1];
            int bitrate = targetBitrate;
            int maxFps = targetMaxFps;
            int startRotation = di.rotation;
            reconfigRequested.set(false);

            MediaCodec codec = null;
            Surface inputSurface = null;
            Object virtualDisplayHandle = null;

            try {
                MediaFormat format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, encW, encH);
                format.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
                format.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
                format.setInteger(MediaFormat.KEY_FRAME_RATE, maxFps);
                format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2);
                format.setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100_000L);
                format.setInteger(MediaFormat.KEY_PRIORITY, 0);
                // Enforce zero B-frames & standard SDR BT.709 (prevents MTK Dimensity green corruption)
                format.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
                format.setInteger(MediaFormat.KEY_COLOR_STANDARD, MediaFormat.COLOR_STANDARD_BT709);
                format.setInteger(MediaFormat.KEY_COLOR_RANGE, MediaFormat.COLOR_RANGE_LIMITED);
                format.setInteger(MediaFormat.KEY_COLOR_TRANSFER, MediaFormat.COLOR_TRANSFER_SDR_VIDEO);
                if (Build.VERSION.SDK_INT >= 30) {
                    format.setInteger("low-latency", 1);
                }
                try {
                    format.setInteger(MediaFormat.KEY_OPERATING_RATE, maxFps);
                } catch (Throwable ignored) {
                }

                codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
                try {
                    codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
                } catch (Throwable cfgErr) {
                    // Retry without optional vendor keys (still keep max-bframes=0)
                    MediaFormat safeFmt = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, encW, encH);
                    safeFmt.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
                    safeFmt.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
                    safeFmt.setInteger(MediaFormat.KEY_FRAME_RATE, maxFps);
                    safeFmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2);
                    safeFmt.setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100_000L);
                    safeFmt.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
                    codec.configure(safeFmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
                }

                inputSurface = codec.createInputSurface();
                virtualDisplayHandle = displayHelper.createMirrorDisplay(encW, encH, di.width, di.height, inputSurface);
                if (virtualDisplayHandle == null) {
                    sendMeta(out, writeLock, encW, encH, di, false, "virtual_display_unavailable");
                    sendPacket(out, writeLock, PKT_ERROR, di, encW, encH,
                            "VIRTUAL_DISPLAY_UNAVAILABLE".getBytes(StandardCharsets.UTF_8));
                    return;
                }

                codec.start();
                consecutiveFail = 0;
                sendMeta(out, writeLock, encW, encH, di, true, "mediacodec");

                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                long lastRotCheck = SystemClock.uptimeMillis();

                while (alive.get() && !reconfigRequested.get()) {
                    if (syncFrameRequested.compareAndSet(true, false)) {
                        try {
                            android.os.Bundle params = new android.os.Bundle();
                            params.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
                            codec.setParameters(params);
                        } catch (Throwable ignored) {
                        }
                    }
                    long now = SystemClock.uptimeMillis();
                    if (now - lastRotCheck >= 280L) {
                        lastRotCheck = now;
                        DisplayInfoState cur = displayHelper.getDisplayInfo();
                        if (cur.rotation != startRotation || cur.width != di.width || cur.height != di.height) {
                            break; // Rebuild encoder immediately for new orientation!
                        }
                    }

                    int idx = codec.dequeueOutputBuffer(info, 25_000L);
                    if (idx >= 0) {
                        try {
                            ByteBuffer buf = codec.getOutputBuffer(idx);
                            if (buf != null && info.size > 0) {
                                buf.position(info.offset);
                                buf.limit(info.offset + info.size);
                                byte[] data = new byte[info.size];
                                buf.get(data);

                                byte pktType;
                                if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                                    pktType = PKT_CONFIG;
                                } else if ((info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0) {
                                    pktType = PKT_KEY;
                                } else {
                                    pktType = PKT_DELTA;
                                }
                                sendPacket(out, writeLock, pktType, di, encW, encH, data);
                            }
                        } finally {
                            codec.releaseOutputBuffer(idx, false);
                        }
                    }
                }
            } catch (Throwable err) {
                consecutiveFail++;
                System.err.println("VIDEO_ERR (#" + consecutiveFail + "): " + err);
                err.printStackTrace(System.err);
                sendPacket(out, writeLock, PKT_ERROR, di, encW, encH,
                        ("VIDEO_ERR:" + err.getClass().getSimpleName() + ":" + err.getMessage()).getBytes(StandardCharsets.UTF_8));
                if (consecutiveFail >= 3) {
                    return;
                }
                SystemClock.sleep(300L);
            } finally {
                displayHelper.releaseMirrorDisplay(virtualDisplayHandle);
                if (codec != null) {
                    try { codec.stop(); } catch (Throwable ignored) {}
                    try { codec.release(); } catch (Throwable ignored) {}
                }
                if (inputSurface != null) {
                    try { inputSurface.release(); } catch (Throwable ignored) {}
                }
            }
        }
    }

    private static void sendMeta(
            DataOutputStream out,
            Object writeLock,
            int encW,
            int encH,
            DisplayInfoState di,
            boolean videoOk,
            String videoEngine
    ) {
        String json = "{\"video_ok\":" + videoOk
                + ",\"engine\":\"" + videoEngine + "\""
                + ",\"width\":" + encW
                + ",\"height\":" + encH
                + ",\"phys_w\":" + di.width
                + ",\"phys_h\":" + di.height
                + ",\"rotation\":" + di.rotation
                + ",\"landscape\":" + (di.width > di.height)
                + ",\"fps\":" + targetMaxFps
                + ",\"bitrate\":" + targetBitrate
                + "}";
        sendPacket(out, writeLock, PKT_META, di, encW, encH, json.getBytes(StandardCharsets.UTF_8));
    }

    private static void sendPacket(
            DataOutputStream out,
            Object writeLock,
            byte type,
            DisplayInfoState di,
            int encW,
            int encH,
            byte[] payload
    ) {
        int flags = ((di.width > di.height) ? 1 : 0) | ((di.rotation & 0x3) << 1);
        synchronized (writeLock) {
            try {
                out.writeByte(MAGIC);
                out.writeByte(type);
                out.writeByte(flags);
                out.writeByte(0);
                out.writeShort(encW & 0xFFFF);
                out.writeShort(encH & 0xFFFF);
                out.writeShort(di.width & 0xFFFF);
                out.writeShort(di.height & 0xFFFF);
                out.writeInt(payload.length);
                out.write(payload);
                out.flush();
            } catch (IOException ignored) {
            }
        }
    }

    private static int[] computeAlignedSize(int physW, int physH, int shortSide) {
        int baseShort = Math.min(physW, physH);
        if (baseShort <= 0) return new int[]{540, 1200};
        double scale = Math.min(1.0, shortSide / (double) baseShort);
        int w = Math.max(160, ((int) Math.round(physW * scale / 8.0)) * 8);
        int h = Math.max(160, ((int) Math.round(physH * scale / 8.0)) * 8);
        return new int[]{w, h};
    }

    private static int parseInt(String s, int def) {
        try {
            return Integer.parseInt(s);
        } catch (Throwable t) {
            return def;
        }
    }

    // ==================== Display & VirtualDisplay Helper ====================
    static final class DisplayInfoState {
        final int width;
        final int height;
        final int rotation;

        DisplayInfoState(int w, int h, int r) {
            this.width = w;
            this.height = h;
            this.rotation = r;
        }
    }

    static final class DisplayHelper {
        private Object dmg;
        private Method getDisplayInfoMethod;

        DisplayHelper() {
            try {
                Class<?> dmgClass = Class.forName("android.hardware.display.DisplayManagerGlobal");
                Method getInst = dmgClass.getMethod("getInstance");
                dmg = getInst.invoke(null);
                getDisplayInfoMethod = dmgClass.getMethod("getDisplayInfo", int.class);
            } catch (Throwable t) {
                System.err.println("DMG_INIT_ERR: " + t);
            }
        }

        DisplayInfoState getDisplayInfo() {
            try {
                if (dmg != null && getDisplayInfoMethod != null) {
                    Object info = getDisplayInfoMethod.invoke(dmg, 0);
                    if (info != null) {
                        Class<?> cls = info.getClass();
                        int w = cls.getField("logicalWidth").getInt(info);
                        int h = cls.getField("logicalHeight").getInt(info);
                        int r = cls.getField("rotation").getInt(info);
                        if (w > 0 && h > 0) return new DisplayInfoState(w, h, r);
                    }
                }
            } catch (Throwable ignored) {
            }
            return new DisplayInfoState(1080, 2400, 0);
        }

        Object createMirrorDisplay(int encW, int encH, int physW, int physH, Surface surface) {
            // Method 1 (Android 14-17 preferred): DisplayManager.createVirtualDisplay(String, int, int, int, Surface)
            try {
                Class<?> dmCls = Class.forName("android.hardware.display.DisplayManager");
                Method m = dmCls.getMethod("createVirtualDisplay", String.class, int.class, int.class, int.class, Surface.class);
                Object vd = m.invoke(null, "perfscope", encW, encH, 0, surface);
                if (vd != null) return vd;
            } catch (Throwable t) {
                System.err.println("VD_METHOD1_FAIL: " + t);
            }

            // Method 2 (Android 10-14 fallback): SurfaceControl.createDisplay
            try {
                Class<?> sc = Class.forName("android.view.SurfaceControl");
                Method createDisp = sc.getMethod("createDisplay", String.class, boolean.class);
                IBinder token = (IBinder) createDisp.invoke(null, "perfscope", false);
                if (token != null) {
                    sc.getMethod("openTransaction").invoke(null);
                    try {
                        sc.getMethod("setDisplaySurface", IBinder.class, Surface.class).invoke(null, token, surface);
                        android.graphics.Rect srcRect = new android.graphics.Rect(0, 0, physW, physH);
                        android.graphics.Rect dstRect = new android.graphics.Rect(0, 0, encW, encH);
                        sc.getMethod("setDisplayProjection", IBinder.class, int.class,
                                android.graphics.Rect.class, android.graphics.Rect.class)
                                .invoke(null, token, 0, srcRect, dstRect);
                        sc.getMethod("setDisplayLayerStack", IBinder.class, int.class).invoke(null, token, 0);
                    } finally {
                        sc.getMethod("closeTransaction").invoke(null);
                    }
                    return token;
                }
            } catch (Throwable t) {
                System.err.println("VD_METHOD2_FAIL: " + t);
            }

            return null;
        }

        void releaseMirrorDisplay(Object handle) {
            if (handle == null) return;
            try {
                if (handle instanceof VirtualDisplay) {
                    ((VirtualDisplay) handle).release();
                } else if (handle instanceof IBinder) {
                    Class<?> sc = Class.forName("android.view.SurfaceControl");
                    sc.getMethod("destroyDisplay", IBinder.class).invoke(null, handle);
                } else {
                    Method rel = handle.getClass().getMethod("release");
                    rel.invoke(handle);
                }
            } catch (Throwable ignored) {
            }
        }
    }

    // ==================== InputManager Low-Latency Injector ====================
    static final class InputHelper {
        private Object imInstance;
        private Method injectMethod;
        private long touchDownTime = 0L;
        private final MotionEvent.PointerProperties[] props = new MotionEvent.PointerProperties[1];
        private final MotionEvent.PointerCoords[] coords = new MotionEvent.PointerCoords[1];

        InputHelper() {
            props[0] = new MotionEvent.PointerProperties();
            props[0].id = 0;
            props[0].toolType = MotionEvent.TOOL_TYPE_FINGER;
            coords[0] = new MotionEvent.PointerCoords();

            String[] classes = new String[]{
                    "android.hardware.input.InputManagerGlobal", // Android 14-17
                    "android.hardware.input.InputManager"        // Android 10-13
            };
            for (String cname : classes) {
                try {
                    Class<?> cls = Class.forName(cname);
                    Method getInst = cls.getMethod("getInstance");
                    Object inst = getInst.invoke(null);
                    if (inst != null) {
                        Method inj = cls.getMethod("injectInputEvent", InputEvent.class, int.class);
                        this.imInstance = inst;
                        this.injectMethod = inj;
                        break;
                    }
                } catch (Throwable ignored) {
                }
            }
            if (injectMethod == null) {
                System.err.println("INPUT_INIT_WARN: Failed to bind InputManager");
            }
        }

        private void inject(InputEvent ev) {
            if (imInstance == null || injectMethod == null) return;
            try {
                // mode 0 = INJECT_INPUT_EVENT_MODE_ASYNC (non-blocking, < 1ms)
                injectMethod.invoke(imInstance, ev, 0);
            } catch (Throwable t) {
                System.err.println("INJECT_ERR: " + t);
            }
        }

        void injectTouch(int action, float x, float y) {
            long now = SystemClock.uptimeMillis();
            if (action == MotionEvent.ACTION_DOWN) {
                touchDownTime = now;
            } else if (touchDownTime == 0L) {
                touchDownTime = now;
            }

            coords[0].clear();
            coords[0].x = x;
            coords[0].y = y;
            coords[0].pressure = (action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_CANCEL) ? 0.0f : 1.0f;
            coords[0].size = 1.0f;

            MotionEvent ev = MotionEvent.obtain(
                    touchDownTime,
                    now,
                    action,
                    1,
                    props,
                    coords,
                    0,
                    0,
                    1.0f,
                    1.0f,
                    0,
                    0,
                    InputDevice.SOURCE_TOUCHSCREEN,
                    0
            );
            try {
                inject(ev);
            } finally {
                ev.recycle();
            }
            if (action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_CANCEL) {
                touchDownTime = 0L;
            }
        }

        void injectScroll(float x, float y, float vScroll) {
            long now = SystemClock.uptimeMillis();
            MotionEvent.PointerProperties[] sp = new MotionEvent.PointerProperties[1];
            sp[0] = new MotionEvent.PointerProperties();
            sp[0].id = 0;
            sp[0].toolType = MotionEvent.TOOL_TYPE_MOUSE;

            MotionEvent.PointerCoords[] sc = new MotionEvent.PointerCoords[1];
            sc[0] = new MotionEvent.PointerCoords();
            sc[0].x = x;
            sc[0].y = y;
            sc[0].setAxisValue(MotionEvent.AXIS_VSCROLL, vScroll);

            MotionEvent ev = MotionEvent.obtain(
                    now,
                    now,
                    MotionEvent.ACTION_SCROLL,
                    1,
                    sp,
                    sc,
                    0,
                    0,
                    1.0f,
                    1.0f,
                    0,
                    0,
                    InputDevice.SOURCE_MOUSE,
                    0
            );
            try {
                inject(ev);
            } finally {
                ev.recycle();
            }
        }

        void injectKey(int keyCode, boolean down) {
            long now = SystemClock.uptimeMillis();
            KeyEvent ev = new KeyEvent(
                    now,
                    now,
                    down ? KeyEvent.ACTION_DOWN : KeyEvent.ACTION_UP,
                    keyCode,
                    0,
                    0,
                    KeyCharacterMap.VIRTUAL_KEYBOARD,
                    0,
                    0,
                    InputDevice.SOURCE_KEYBOARD
            );
            inject(ev);
        }

        void injectAsciiFallback(String text) {
            KeyCharacterMap kcm = KeyCharacterMap.load(KeyCharacterMap.VIRTUAL_KEYBOARD);
            KeyEvent[] events = kcm.getEvents(text.toCharArray());
            if (events != null) {
                for (KeyEvent ev : events) {
                    inject(ev);
                }
            }
        }
    }

    // ==================== Clipboard Helper (UTF-8 / Chinese Input) ====================
    static final class ClipboardHelper {
        private Object iClipboard;

        ClipboardHelper() {
            try {
                Class<?> sm = Class.forName("android.os.ServiceManager");
                IBinder binder = (IBinder) sm.getMethod("getService", String.class).invoke(null, "clipboard");
                if (binder != null) {
                    Class<?> stub = Class.forName("android.content.IClipboard$Stub");
                    iClipboard = stub.getMethod("asInterface", IBinder.class).invoke(null, binder);
                }
            } catch (Throwable t) {
                System.err.println("CLIP_INIT_ERR: " + t);
            }
        }

        boolean setText(String text) {
            if (iClipboard == null) return false;
            ClipData clip = ClipData.newPlainText("perfscope", text);
            String pkg = "com.android.shell";
            for (Method m : iClipboard.getClass().getMethods()) {
                if (!"setPrimaryClip".equals(m.getName())) continue;
                Class<?>[] p = m.getParameterTypes();
                try {
                    if (p.length == 2 && p[0] == ClipData.class && p[1] == String.class) {
                        m.invoke(iClipboard, clip, pkg);
                        return true;
                    }
                    if (p.length == 3 && p[0] == ClipData.class && p[1] == String.class && p[2] == int.class) {
                        m.invoke(iClipboard, clip, pkg, 0);
                        return true;
                    }
                    if (p.length == 4 && p[0] == ClipData.class && p[1] == String.class && p[2] == String.class && p[3] == int.class) {
                        m.invoke(iClipboard, clip, pkg, null, 0);
                        return true;
                    }
                    if (p.length == 5 && p[0] == ClipData.class && p[1] == String.class && p[2] == String.class && p[3] == int.class && p[4] == int.class) {
                        m.invoke(iClipboard, clip, pkg, null, 0, 0);
                        return true;
                    }
                    if (p.length == 6 && p[0] == ClipData.class && p[1] == String.class && p[2] == String.class && p[3] == int.class && p[4] == int.class && p[5] == boolean.class) {
                        m.invoke(iClipboard, clip, pkg, null, 0, 0, true);
                        return true;
                    }
                } catch (Throwable ignored) {
                }
            }
            return false;
        }
    }
}
