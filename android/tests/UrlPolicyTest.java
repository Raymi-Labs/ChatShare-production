package tv.chatshare.android;
public final class UrlPolicyTest {
    public static void main(String[] args) {
        String[] allowed = {"https://chatshare.tv/", "https://www.chatshare.tv/login", "https://mirror.chatshare.tv/c/test",
            "https://public.chatshare.tv/", "https://chat.chatshare.tv/", "https://chatshare.tv:443/app"};
        String[] denied = {"http://chatshare.tv/", "https://chatshare.tv.evil.example/", "https://evilchatshare.tv/",
            "https://chatshare.tv@evil.example/", "https://user@chatshare.tv/", "https://chatshare.tv:8443/",
            "javascript:alert(1)", "file:///etc/passwd", "content://private/data", "intent://test",
            "https://control.mirror.chatshare.tv/", "https://127.0.0.1/", "https://chatshare.tv\\@evil.example/",
            "https://chatshare.tv./", "https://chatshare.tv%2eevil.example/", "not a URL"};
        for(String url : allowed) if(!UrlPolicy.trusted(url))throw new AssertionError("Allowed URL rejected");
        for(String url : denied) if(UrlPolicy.trusted(url))throw new AssertionError("Unsafe URL accepted");
        System.out.println("URL policy: " + (allowed.length + denied.length) + " checks passed");
        if(!DownloadNames.safe("../../a.txt").equals("_.._a.txt"))throw new AssertionError("Traversal filename");
        if(!DownloadNames.safe("\n../x").equals("_.._x"))throw new AssertionError("Control filename");
        if(!DownloadNames.safe("...").equals("download"))throw new AssertionError("Empty filename");
        if(DownloadNames.safe(new String(new char[150]).replace('\0','a')).length()!=120)throw new AssertionError("Filename limit");
        System.out.println("Download filenames: 4 checks passed");
    }
}
