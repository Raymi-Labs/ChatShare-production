package tv.chatshare.android;
import java.io.*;
import java.net.*;
import java.util.*;
public final class SafeDownloadTest {
    static class Response extends HttpURLConnection {
        final int status;final String location;final long size;
        Response(URL url,int status,String location,long size){super(url);this.status=status;this.location=location;this.size=size;}
        public void disconnect(){} public void connect(){} public boolean usingProxy(){return false;}
        public int getResponseCode(){if(getInstanceFollowRedirects())throw new AssertionError("auto redirect");return status;}
        public String getHeaderField(String n){return "Location".equals(n)?location:null;}
        public long getContentLengthLong(){return size;}
        public InputStream getInputStream(){return new ByteArrayInputStream("proof".getBytes());}
    }
    static void check(boolean ok){if(!ok)throw new AssertionError();}
    static void blocked(String address,String location)throws Exception {
        List<Response> opened=new ArrayList<>();
        try{SafeDownload.transfer(address,"synthetic-cookie","test",new ByteArrayOutputStream(),url->{Response r=new Response(url,302,location,0);opened.add(r);return r;});throw new AssertionError("unsafe download accepted");}
        catch(IOException expected){check(opened.size()<=1);}
    }
    public static void main(String[] args)throws Exception {
        List<Response> opened=new ArrayList<>();ByteArrayOutputStream output=new ByteArrayOutputStream();
        long bytes=SafeDownload.transfer("https://chatshare.tv/file","synthetic-cookie","test",output,url->{Response r=new Response(url,opened.isEmpty()?302:200,opened.isEmpty()?"/final":null,5);opened.add(r);return r;});
        check(bytes==5&&output.toString().equals("proof")&&opened.size()==2);
        for(Response r:opened)check("synthetic-cookie".equals(r.getRequestProperty("Cookie")));
        for(String destination:new String[]{"https://evil.example/file","https://mirror.chatshare.tv/file","http://chatshare.tv/file","https://user@chatshare.tv/file","https://chatshare.tv:8443/file"})blocked("https://chatshare.tv/file",destination);
        blocked("https://evil.example/file","/next");
        for(int status:new int[]{401,404,500}){
            try{SafeDownload.transfer("https://chatshare.tv/file",null,null,output,url->new Response(url,status,null,5));throw new AssertionError("failed HTTP accepted");}catch(IOException expected){}
        }
        for(long length:new long[]{SafeDownload.MAX_BYTES+1,6}){
            try{SafeDownload.transfer("https://chatshare.tv/file",null,null,output,url->new Response(url,200,null,length));throw new AssertionError("bad length accepted");}catch(IOException expected){}
        }
        try {
            SafeDownload.transfer("https://chatshare.tv/file",null,null,new OutputStream(){public void write(int b){}public void write(byte[] b,int o,int n){}},url->new Response(url,200,null,-1){
                public InputStream getInputStream(){return new InputStream(){long remaining=SafeDownload.MAX_BYTES+1;public int read(){if(remaining--<=0)return -1;return 0;}public int read(byte[] b){if(remaining<=0)return -1;int n=(int)Math.min(remaining,b.length);remaining-=n;return n;}};}
            });throw new AssertionError("unbounded stream accepted");
        } catch(IOException expected){check("too_large".equals(expected.getMessage()));}
        final int[] count={0};
        try{SafeDownload.transfer("https://chatshare.tv/file",null,null,output,url->{count[0]++;return new Response(url,302,"/loop",0);});throw new AssertionError("loop accepted");}catch(IOException expected){check(count[0]==6);}
        System.out.println("Safe HTTPS download: same-origin success, 6 boundary, 3 status, 3 length and redirect-loop scenarios passed");
    }
}
