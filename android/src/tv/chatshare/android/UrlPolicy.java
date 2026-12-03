package tv.chatshare.android;
import java.net.URI;
import java.util.*;

final class UrlPolicy {
    private static final Set<String> HOSTS = new HashSet<>(Arrays.asList(
        "chatshare.tv", "www.chatshare.tv", "mirror.chatshare.tv", "public.chatshare.tv", "chat.chatshare.tv"));
    static boolean trusted(String value) {
        try {
            URI uri = new URI(value);
            return "https".equalsIgnoreCase(uri.getScheme()) && uri.getHost() != null
                && HOSTS.contains(uri.getHost().toLowerCase(Locale.ROOT))
                && uri.getRawUserInfo() == null && (uri.getPort() == -1 || uri.getPort() == 443);
        } catch (Exception e) { return false; }
    }
}
