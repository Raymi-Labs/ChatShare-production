package tv.chatshare.android;
import java.io.*;
import java.net.*;

/** Never let an automatic redirect carry a session header to another origin. */
final class SafeDownload {
    interface Connections { HttpURLConnection open(URL url) throws IOException; }
    static final long MAX_BYTES = 32L * 1024 * 1024;
    static boolean sameOrigin(URL a,URL b) {
        return a.getProtocol().equalsIgnoreCase(b.getProtocol()) && a.getHost().equalsIgnoreCase(b.getHost())
            && (a.getPort()==-1?443:a.getPort())==(b.getPort()==-1?443:b.getPort());
    }
    static long transfer(String address,String cookie,String userAgent,OutputStream output,Connections connections) throws IOException {
        URL first=new URL(address),current=first;
        if(!UrlPolicy.trusted(first.toString()))throw new IOException("untrusted_download");
        for(int redirects=0;redirects<=5;redirects++) {
            if(!sameOrigin(first,current)||!UrlPolicy.trusted(current.toString()))throw new IOException("cross_origin_redirect");
            HttpURLConnection connection=connections.open(current);
            try {
                connection.setInstanceFollowRedirects(false);
                connection.setConnectTimeout(15000);connection.setReadTimeout(30000);
                if(cookie!=null)connection.setRequestProperty("Cookie",cookie);
                if(userAgent!=null)connection.setRequestProperty("User-Agent",userAgent);
                int status=connection.getResponseCode();
                if(status==301||status==302||status==303||status==307||status==308) {
                    String location=connection.getHeaderField("Location");
                    if(location==null)throw new IOException("missing_redirect");
                    current=new URL(current,location);continue;
                }
                if(status!=200)throw new IOException("download_status");
                if(connection.getContentLengthLong()>MAX_BYTES)throw new IOException("too_large");
                long total=0;
                try(InputStream input=connection.getInputStream()) {
                    byte[] buffer=new byte[8192];int n;
                    while((n=input.read(buffer))!=-1) {
                        total+=n;if(total>MAX_BYTES)throw new IOException("too_large");
                        output.write(buffer,0,n);
                    }
                }
                long expected=connection.getContentLengthLong();
                if(expected>=0&&total!=expected)throw new IOException("incomplete_download");
                return total;
            }finally {connection.disconnect();}
        }
        throw new IOException("too_many_redirects");
    }
}
