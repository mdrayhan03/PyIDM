package org.pyidm;

import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import org.json.JSONObject;
import java.util.Map;

public class SniffWebViewClient extends WebViewClient {
    private final SniffCallback callback;

    public SniffWebViewClient(SniffCallback callback) {
        this.callback = callback;
    }

    @Override
    public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
        if (callback != null && request != null && request.getUrl() != null) {
            try {
                String url = request.getUrl().toString();
                Map<String, String> headers = request.getRequestHeaders();
                String headersJson = headers != null ? new JSONObject(headers).toString() : "{}";
                callback.onRequest(url, headersJson);
            } catch (Exception ignored) {
            }
        }
        return super.shouldInterceptRequest(view, request);
    }
}
