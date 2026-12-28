package org.pyidm;

public interface SniffCallback {
    void onRequest(String url, String headersJson);
}
