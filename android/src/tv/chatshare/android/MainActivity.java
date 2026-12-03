package tv.chatshare.android;

import android.app.*;
import android.content.*;
import android.graphics.Color;
import android.net.Uri;
import android.os.*;
import android.view.*;
import android.webkit.*;
import android.widget.*;
import java.util.*;
import java.io.*;
import android.provider.MediaStore;
import org.json.JSONObject;

/** Online client only: credentials, inventory and business rules remain on the server. */
public class MainActivity extends Activity {
    private WebView web;
    private LinearLayout root;
    private ProgressBar progress;
    private ValueCallback<Uri[]> chooser;
    private View fullscreen;
    private WebChromeClient.CustomViewCallback fullscreenCallback;
    private WebMessagePort downloadPort;
    private String downloadDocument;
    private int downloadGeneration;
    private static final int FILE_PICKER = 100;
    private static final String HOME = "https://chatshare.tv/";

    static boolean trusted(Uri uri) {
        return UrlPolicy.trusted(uri.toString());
    }

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        // Enabled only for the development APK; the release builder removes this capability.
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG);
        root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(247,245,236));
        root.setOnApplyWindowInsetsListener((v,insets) -> {
            v.setPadding(insets.getSystemWindowInsetLeft(),insets.getSystemWindowInsetTop(),
                insets.getSystemWindowInsetRight(),insets.getSystemWindowInsetBottom());
            return insets;
        });
        progress = new ProgressBar(this,null,android.R.attr.progressBarStyleHorizontal);
        root.addView(progress,new LinearLayout.LayoutParams(-1,6));
        web = new WebView(this);
        root.addView(web,new LinearLayout.LayoutParams(-1,0,1));
        setContentView(root);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(true); // User-selected SAF content only; no filesystem permission.
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setMediaPlaybackRequiresUserGesture(true);
        s.setSupportMultipleWindows(true);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web,false);
        web.setWebViewClient(new WebViewClient() {
            @Override public void onPageStarted(WebView v,String url,android.graphics.Bitmap icon) {
                downloadGeneration++;
                downloadDocument=null;
                if(downloadPort!=null){downloadPort.close();downloadPort=null;}
            }
            @Override public boolean shouldOverrideUrlLoading(WebView v,WebResourceRequest r) {
                if (!r.isForMainFrame()) return false;
                if (trusted(r.getUrl())) return false;
                external(r.getUrl());
                return true;
            }
            @Override public void onPageFinished(WebView v,String url) {
                CookieManager.getInstance().flush();
                installBlobDownload(url);
            }
            @Override public void onReceivedError(WebView v,WebResourceRequest r,WebResourceError e) {
                if(r.isForMainFrame()) new AlertDialog.Builder(MainActivity.this)
                    .setTitle("页面未能加载")
                    .setMessage("请检查网络。返回后可重新进入，不会自动重发聊天消息。")
                    .setPositiveButton("知道了",null).show();
            }
            // TLS errors use WebView's default cancellation. Never bypass certificate validation.
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public void onProgressChanged(WebView v,int value) {
                progress.setProgress(value);
                progress.setVisibility(value==100?View.GONE:View.VISIBLE);
            }
            @Override public boolean onShowFileChooser(WebView v,ValueCallback<Uri[]> callback,FileChooserParams params) {
                if(chooser!=null) chooser.onReceiveValue(null);
                chooser=callback;
                Intent i=new Intent(Intent.ACTION_OPEN_DOCUMENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType("*/*");
                String[] types=Arrays.stream(params.getAcceptTypes()).filter(t->t.contains("/")).toArray(String[]::new);
                if(types.length>0) i.putExtra(Intent.EXTRA_MIME_TYPES,types);
                i.putExtra(Intent.EXTRA_ALLOW_MULTIPLE,params.getMode()==FileChooserParams.MODE_OPEN_MULTIPLE);
                try { startActivityForResult(i,FILE_PICKER); }
                catch(ActivityNotFoundException e) { chooser.onReceiveValue(null);chooser=null;toast("手机没有可用的文件选择器"); }
                return true;
            }
            @Override public void onShowCustomView(View view,CustomViewCallback callback) {
                if(fullscreen!=null){callback.onCustomViewHidden();return;}
                fullscreen=view;fullscreenCallback=callback;web.setVisibility(View.GONE);
                root.addView(view,new LinearLayout.LayoutParams(-1,0,1));
            }
            @Override public void onHideCustomView(){leaveFullscreen();}
            @Override public boolean onCreateWindow(WebView view,boolean dialog,boolean gesture,Message result) {
                if(!gesture) return false;
                WebView popup=new WebView(MainActivity.this);
                popup.setWebViewClient(new WebViewClient(){
                    @Override public boolean shouldOverrideUrlLoading(WebView v,WebResourceRequest request){
                        Uri uri=request.getUrl();
                        if(trusted(uri)) web.loadUrl(uri.toString()); else external(uri);
                        v.destroy();return true;
                    }
                });
                ((WebView.WebViewTransport)result.obj).setWebView(popup);result.sendToTarget();return true;
            }
            @Override public void onPermissionRequest(PermissionRequest request){request.deny();}
        });
        web.setDownloadListener((url,ua,disposition,mime,length)->download(url,ua,disposition,mime));
        if(saved==null || web.restoreState(saved)==null) web.loadUrl(HOME);
    }

    private void installBlobDownload(String url) {
        if(!trusted(Uri.parse(url)) || url.equals(downloadDocument))return;
        downloadDocument=url;
        final int generation=downloadGeneration;
        final String document=url;
        try(InputStream input=getAssets().open("blob-download.js")) {
            ByteArrayOutputStream bytes=new ByteArrayOutputStream();
            byte[] buffer=new byte[4096];int n;
            while((n=input.read(buffer))!=-1)bytes.write(buffer,0,n);
            final String script=new String(bytes.toByteArray(),java.nio.charset.StandardCharsets.UTF_8);
            web.evaluateJavascript(script,result->{
                if(generation!=downloadGeneration || !document.equals(web.getUrl()))return;
                WebMessagePort[] pair=web.createWebMessageChannel();
                downloadPort=pair[0];
                downloadPort.setWebMessageCallback(new WebMessagePort.WebMessageCallback(){
                    @Override public void onMessage(WebMessagePort port,WebMessage message){
                        if(generation!=downloadGeneration || !trusted(Uri.parse(web.getUrl())))return;
                        saveBlob(message.getData());
                    }
                });
                Uri source=Uri.parse(document);
                Uri origin=new Uri.Builder().scheme("https").authority(source.getAuthority()).build();
                web.postWebMessage(new WebMessage("chatshare-download-port",new WebMessagePort[]{pair[1]}),origin);
            });
        }catch(IOException e){toast("文件保存功能初始化失败");}
    }

    private void saveBlob(String value) {
        final int limit=32*1024*1024;
        if(value==null || value.length()>limit*4/3+8192){toast("该文件超过32MB，请在浏览器下载");return;}
        try {
            JSONObject data=new JSONObject(value);
            if(data.has("error")){
                toast("too_large".equals(data.optString("error"))?"该文件超过32MB，请在浏览器下载":"读取文件失败，未保存");return;
            }
            final String filename=DownloadNames.safe(data.getString("filename"));
            final String mime=data.optString("mime","application/octet-stream");
            final byte[] content=android.util.Base64.decode(data.getString("data"),android.util.Base64.NO_WRAP);
            if(content.length>limit){toast("该文件超过32MB，请在浏览器下载");return;}
            new Thread(()->{
                Uri target=null;
                try {
                    ContentValues metadata=new ContentValues();
                    metadata.put(MediaStore.MediaColumns.DISPLAY_NAME,filename);
                    metadata.put(MediaStore.MediaColumns.MIME_TYPE,mime.matches("[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+")?mime:"application/octet-stream");
                    metadata.put(MediaStore.MediaColumns.RELATIVE_PATH,Environment.DIRECTORY_DOWNLOADS);
                    metadata.put(MediaStore.MediaColumns.IS_PENDING,1);
                    target=getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI,metadata);
                    if(target==null)throw new IOException("destination_unavailable");
                    try(OutputStream output=getContentResolver().openOutputStream(target)){
                        if(output==null)throw new IOException("destination_unavailable");
                        output.write(content);
                    }
                    ContentValues done=new ContentValues();done.put(MediaStore.MediaColumns.IS_PENDING,0);
                    getContentResolver().update(target,done,null,null);
                    runOnUiThread(()->toast("已保存到下载目录："+filename));
                }catch(Exception e){
                    if(target!=null)getContentResolver().delete(target,null,null);
                    runOnUiThread(()->toast("保存失败，未生成完整文件"));
                }
            },"chatshare-file-save").start();
        }catch(Exception e){toast("文件数据无效，未保存");}
    }

    private void download(String url,String ua,String disposition,String mime) {
        Uri uri=Uri.parse(url);
        if(!trusted(uri)) {toast("此文件地址需在浏览器中打开");return;}
        final String cookie=CookieManager.getInstance().getCookie(url);
        final String filename=DownloadNames.safe(URLUtil.guessFileName(url,disposition,mime));
        toast("正在保存文件，请稍候");
        new Thread(()->{
            Uri target=null;
            try {
                ContentValues metadata=new ContentValues();
                metadata.put(MediaStore.MediaColumns.DISPLAY_NAME,filename);
                metadata.put(MediaStore.MediaColumns.MIME_TYPE,mime!=null&&mime.matches("[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+")?mime:"application/octet-stream");
                metadata.put(MediaStore.MediaColumns.RELATIVE_PATH,Environment.DIRECTORY_DOWNLOADS);
                metadata.put(MediaStore.MediaColumns.IS_PENDING,1);
                target=getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI,metadata);
                if(target==null)throw new IOException("destination_unavailable");
                try(OutputStream output=getContentResolver().openOutputStream(target)){
                    if(output==null)throw new IOException("destination_unavailable");
                    SafeDownload.transfer(url,cookie,ua,output,address->(java.net.HttpURLConnection)address.openConnection());
                }
                ContentValues done=new ContentValues();done.put(MediaStore.MediaColumns.IS_PENDING,0);
                getContentResolver().update(target,done,null,null);
                runOnUiThread(()->toast("已保存到下载目录："+filename));
            }catch(Exception e){
                if(target!=null)getContentResolver().delete(target,null,null);
                runOnUiThread(()->toast("保存失败：文件可能过期、超过32MB或需要跨站跳转，未保留未完成文件"));
            }
        },"chatshare-https-save").start();
    }
    private void external(Uri uri) {
        String scheme=uri.getScheme();
        if(!Arrays.asList("https","mailto","tel","alipays","weixin","mqqapi").contains(scheme)) {toast("已阻止不支持的链接");return;}
        new AlertDialog.Builder(this).setTitle("打开外部应用？")
            .setMessage("此链接将离开 ChatShare。")
            .setNegativeButton("取消",null)
            .setPositiveButton("继续",(d,w)->{
                try{startActivity(new Intent(Intent.ACTION_VIEW,uri).addCategory(Intent.CATEGORY_BROWSABLE));}
                catch(ActivityNotFoundException e){toast("没有可打开此链接的应用");}
            }).show();
    }
    private void toast(String text){Toast.makeText(this,text,Toast.LENGTH_LONG).show();}
    private void leaveFullscreen(){if(fullscreen!=null){root.removeView(fullscreen);fullscreen=null;web.setVisibility(View.VISIBLE);fullscreenCallback.onCustomViewHidden();fullscreenCallback=null;}}
    @Override protected void onActivityResult(int request,int result,Intent data){
        super.onActivityResult(request,result,data);
        if(request!=FILE_PICKER||chooser==null)return;
        ArrayList<Uri> valid=new ArrayList<>();
        if(result==RESULT_OK&&data!=null){
            if(data.getClipData()!=null) for(int i=0;i<data.getClipData().getItemCount();i++)valid.add(data.getClipData().getItemAt(i).getUri());
            else if(data.getData()!=null)valid.add(data.getData());
        }
        valid.removeIf(u->!"content".equals(u.getScheme())||u.getAuthority()==null||u.getAuthority().startsWith(getPackageName()));
        chooser.onReceiveValue(valid.isEmpty()?null:valid.toArray(new Uri[0]));chooser=null;
    }
    @Override public void onBackPressed(){if(fullscreen!=null)leaveFullscreen();else if(web.canGoBack())web.goBack();else super.onBackPressed();}
    @Override protected void onSaveInstanceState(Bundle state){web.saveState(state);super.onSaveInstanceState(state);}
    @Override protected void onPause(){CookieManager.getInstance().flush();super.onPause();}
    @Override protected void onDestroy(){if(chooser!=null)chooser.onReceiveValue(null);if(downloadPort!=null)downloadPort.close();web.destroy();super.onDestroy();}
}
