package tv.chatshare.android;

final class DownloadNames {
    static String safe(String name) {
        if(name == null) return "download";
        String result = name.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]", "_").trim();
        while(result.startsWith(".")) result = result.substring(1);
        if(result.isEmpty()) return "download";
        return result.length() > 120 ? result.substring(0,120) : result;
    }
}
