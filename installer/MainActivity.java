package local.drapo.splitinstaller;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageInstaller.SessionParams;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.ref.WeakReference;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.Locale;

/** Single-release installer. No network, external storage, code loading, or background service. */
public final class MainActivity extends Activity {
    private static final String TARGET = "jp.co.asobism.drapoker";
    private static final String CERT = "a352a0f442a95f0d88250a305704685d1707157c335b5685fba78f752ce69da5";
    private static final String[] FILES = {"base.apk", "config.arm64_v8a.apk"};
    private static final String[] SHA = {
        "6f1f6c23430e77507f9866b7043d5d991732d5e64abda12c714efca43bed152c",
        "1e1a514c5dd2047f014ac80f3b309d59d76c6ea258f3b4d4c6dc247b2add80b7"
    };
    private static WeakReference<MainActivity> page = new WeakReference<>(null);
    private static boolean busy;
    private static String error;
    private TextView state;
    private Button install, settings;

    private int px(int dp) { return Math.round(getResources().getDisplayMetrics().density*dp); }

    private TextView label(LinearLayout root, String msg, int size) {
        TextView t = new TextView(this);
        t.setText(msg);
        t.setTextSize(size);
        t.setTextColor(Color.rgb(23,41,56));
        t.setPadding(0,px(6),0,px(10));
        root.addView(t);
        return t;
    }

    private Button button(LinearLayout root, String text) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setMinHeight(px(54));
        root.addView(b);
        return b;
    }

    @Override public void onCreate(Bundle bundle) {
        super.onCreate(bundle);
        page = new WeakReference<>(this);
        ScrollView view = new ScrollView(this);
        LinearLayout box = new LinearLayout(this);
        box.setPadding(px(23),px(28),px(23),px(20));
        box.setOrientation(LinearLayout.VERTICAL);
        view.addView(box);
        label(box,"Drapo Local Installer",16);
        label(box,"ドラゴンポーカー",26);
        label(box,"4.13.0  ·  ARM64  ·  2 APKs",16);
        label(box,TARGET,14);
        state=label(box,"",17);
        settings=button(box,"安裝來源設定");
        settings.setOnClickListener(v -> startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                         Uri.parse("package:" + getPackageName()))));
        install=button(box,"安裝兩個已驗證的 APK");
        install.setOnClickListener(v -> begin());
        label(box,"只安裝此版本。兩個檔案均保留原始簽章，由 Android 確認安裝。完成後請關閉這個工具的安裝權限。",15);
        setContentView(view);
    }

    @Override public void onResume() {
        super.onResume();
        page = new WeakReference<>(this);
        update();
    }

    private static String hex(byte[] data) {
        StringBuilder b = new StringBuilder();
        for (byte x:data) b.append(String.format(Locale.ROOT, "%02x", x & 255));
        return b.toString();
    }

    private void update() {
        boolean permitted = getPackageManager().canRequestPackageInstalls();
        settings.setText(permitted ? "管理此工具的安裝權限" : "安裝來源設定");
        settings.setEnabled(!busy);
        install.setVisibility(View.GONE);
        try {
            PackageInfo p = getPackageManager().getPackageInfo(TARGET,PackageManager.GET_SIGNING_CERTIFICATES);
            Signature[] signers = p.signingInfo.getApkContentsSigners();
            boolean valid = p.getLongVersionCode()==224 && p.splitNames!=null &&
                Arrays.asList(p.splitNames).contains("config.arm64_v8a") && signers.length==1 &&
                CERT.equals(hex(MessageDigest.getInstance("SHA-256").digest(signers[0].toByteArray())));
            state.setText(valid ? "已驗證安裝 4.13.0 · 兩個組件齊全" : "已有遊戲，版本或組件不同。未覆寫。");
            return;
        } catch (PackageManager.NameNotFoundException unused) {
            // Fresh install only.
        } catch (Exception e) {
            state.setText("無法核對既有安裝，未覆寫。");
            return;
        }
        if (!Arrays.asList(Build.SUPPORTED_ABIS).contains("arm64-v8a")) {
            state.setText("手機不支援 ARM64。");
        } else if (busy) {
            state.setText("正在驗證檔案並交給 Android 安裝…");
        } else if (!permitted) {
            state.setText("請在 Android 允許這個工具安裝應用程式，然後返回本頁。");
        } else {
            state.setText(error==null ? "準備完成，請確認安裝。" : error);
            install.setVisibility(View.VISIBLE);
        }
    }

    private void begin() {
        if (busy || !getPackageManager().canRequestPackageInstalls()) return;
        busy=true;
        error=null;
        update();
        new Thread(this::stage, "DrapoPackageCheck").start();
    }

    private void stage() {
        PackageInstaller pm = getPackageManager().getPackageInstaller();
        int id=-1;
        try {
            SessionParams options=new SessionParams(SessionParams.MODE_FULL_INSTALL);
            options.setAppPackageName(TARGET);
            options.setRequireUserAction(SessionParams.USER_ACTION_REQUIRED);
            long[] sizes=new long[2];
            for (int i=0; i<FILES.length; i++) {
                try (android.content.res.AssetFileDescriptor fd=getAssets().openFd(FILES[i])) {
                    sizes[i]=fd.getLength();
                }
            }
            options.setSize(sizes[0]+sizes[1]);
            id=pm.createSession(options);
            try (PackageInstaller.Session session=pm.openSession(id)) {
                byte[] buf=new byte[128*1024];
                for (int i=0; i<FILES.length; i++) {
                    MessageDigest sha=MessageDigest.getInstance("SHA-256");
                    long count=0;
                    try (InputStream in=getAssets().open(FILES[i]);
                         OutputStream out=session.openWrite(FILES[i],0,sizes[i])) {
                        for (int n;(n=in.read(buf))!=-1;) {
                            sha.update(buf,0,n);
                            out.write(buf,0,n);
                            count+=n;
                        }
                        session.fsync(out);
                    }
                    if (count!=sizes[i] || !SHA[i].equals(hex(sha.digest()))) {
                        throw new SecurityException("Hash mismatch");
                    }
                }
                Intent callback=new Intent(this,Result.class).setAction(getPackageName()+".INSTALL_RESULT");
                PendingIntent result=PendingIntent.getBroadcast(this,id,callback,
                                        PendingIntent.FLAG_MUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
                session.commit(result.getIntentSender());
            }
        } catch (Exception e) {
            if (id>=0) try {pm.abandonSession(id);} catch(Exception ignored) {}
            runOnUiThread(() -> finishStatus("檔案驗證或安裝失敗 · "+e.getClass().getSimpleName()));
        }
    }

    private static void finishStatus(String msg) {
        error=msg;
        busy=false;
        MainActivity current=page.get();
        if (current!=null && !current.isDestroyed()) current.update();
    }

    public static final class Result extends BroadcastReceiver {
        @Override public void onReceive(Context context,Intent intent) {
            if (!(context.getPackageName()+".INSTALL_RESULT").equals(intent.getAction())) return;
            int status=intent.getIntExtra(PackageInstaller.EXTRA_STATUS,PackageInstaller.STATUS_FAILURE);
            if (status==PackageInstaller.STATUS_PENDING_USER_ACTION) {
                MainActivity current=page.get();
                Intent confirm=intent.getParcelableExtra(Intent.EXTRA_INTENT);
                if (current!=null && current.hasWindowFocus() && confirm!=null) {
                    try { current.startActivity(confirm); return; } catch(Exception ignored) {}
                }
                finishStatus("請保持此頁開啟，再試一次。");
            } else {
                finishStatus(status==PackageInstaller.STATUS_SUCCESS ? null : "Android 安裝結果 · "+status);
            }
        }
    }
}
