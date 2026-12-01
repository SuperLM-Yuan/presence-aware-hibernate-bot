#include "provision_portal.hpp"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/idf_additions.h"
#include "esp_heap_caps.h"
#include "esp_wifi.h"
#include "lwip/sockets.h"

static PortalWifiCallback s_on_wifi = nullptr;
static SemaphoreHandle_t s_mu = nullptr;
static volatile bool s_run = false;
static volatile int s_dns_alive = 0;
static volatile int s_http_alive = 0;
static int s_dns_fd = -1;
static int s_http_fd = -1;

static int s_wst = 0;
static char s_ip[24] = "";
static char s_diag[96] = "";
static char *s_scan_cache = nullptr;
static constexpr size_t SCAN_CACHE_SIZE = 768;

// 热点默认地址。DHCP 把本机宣告为 DNS，手机/平板连上后任意域名查询都解析到此地址。
static const uint8_t AP_IP[4] = {192, 168, 4, 1};

static const char PAGE[] =
    "<!doctype html><html lang=\"zh\"><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>DeskBot-S3 配网</title>"
    "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#0f141e;color:#e8eef8;margin:0;padding:22px}"
    "h1{font-size:22px;margin:0 0 8px}p{color:#9fb0c8;font-size:14px;line-height:1.5}"
    "label{display:block;margin:14px 0 6px;font-size:14px;color:#cfe0f5}"
    "input,button{width:100%;box-sizing:border-box;font-size:16px;padding:12px;border-radius:10px}"
    "input{background:#182131;color:#fff;border:1px solid #2b3a55}"
    "button{margin-top:16px;background:#38d9ff;color:#08101c;font-weight:700;border:0;cursor:pointer}"
    ".sub{margin-top:10px;background:#1d283b;color:#b8d7f5;font-weight:600;padding:10px;font-size:14px}"
    ".net{display:block;width:100%;margin-top:8px;background:#182131;color:#e8eef8;text-align:left;font-weight:500;border:1px solid #26344d}"
    "#st{margin-top:16px;padding:14px;border-radius:10px;background:#161f2e;line-height:1.6;font-size:16px;display:none}</style>"
    "<h1>DeskBot-S3 Wi-Fi 配网</h1>"
    "<p>请选择或填写 2.4GHz Wi-Fi（ESP32-S3 仅支持 2.4GHz；iPhone 热点请开启“最大化兼容性”）。</p>"
    "<form id=\"wf\" method=\"POST\" action=\"/wifi\">"
    "<label>Wi-Fi 名称</label><input id=\"ssid\" name=\"ssid\" maxlength=\"32\" required autocomplete=\"off\">"
    "<label>Wi-Fi 密码（开放网络留空）</label><input name=\"pass\" maxlength=\"64\" type=\"password\" autocomplete=\"off\">"
    "<button type=\"submit\">连接这个 Wi-Fi</button></form>"
    "<div id=\"st\"></div>"
    "<button type=\"button\" class=\"sub\" onclick=\"loadNets(true)\">刷新附近 2.4GHz Wi-Fi 列表</button>"
    "<div id=\"nets\" style=\"margin-top:10px\">正在加载附近网络…</div>"
    "<script>let done=false;"
    "async function poll(){if(done)return;try{const j=await(await fetch('/status')).json();"
    "const el=document.getElementById('st');"
    "if(j.wst==2){done=true;el.style.display='block';el.style.color='#7dffb2';el.style.border='1px solid #2a7f56';"
    "el.textContent='配网完成！请在电脑上打开配套控制软件并确保电脑和机器人在同一wifi下'+(j.ip?'（机器人 IP：'+j.ip+'）':'');}"
    "else if(j.wst==3){el.style.display='block';el.style.color='#ffb020';el.style.border='1px solid #7a5415';el.textContent=j.msg||'没连上，请检查密码和2.4GHz频段';}"
    "else if(j.msg&&j.wst==1){el.style.display='block';el.style.color='#e8eef8';el.style.border='1px solid #2b3a55';el.textContent=j.msg;}"
    "}catch(e){}}"
    "async function loadNets(fresh){const box=document.getElementById('nets');box.textContent=fresh?'正在重新扫描…':'正在加载…';"
    "try{const list=await(await fetch(fresh?'/scan?fresh=1':'/scan')).json();box.innerHTML='';"
    "if(!list.length){box.textContent='暂未搜到周围网络，请手动填写上方名称或点刷新。';return;}"
    "for(const n of list){const b=document.createElement('button');b.type='button';b.className='net';"
    "b.textContent=n.s+'  ('+n.r+' dBm)';"
    "b.onclick=function(){document.getElementById('ssid').value=n.s;};box.appendChild(b);}}"
    "catch(e){box.textContent='列表加载失败，可直接手动填写名称。';}}"
    "poll();setInterval(poll,1000);loadNets(false);</script>";

static void url_decode(char *s) {
    char *r = s;
    char *w = s;
    while (*r) {
        if (*r == '+') {
            *w++ = ' ';
            r++;
        } else if (*r == '%' && isxdigit((unsigned char)r[1]) && isxdigit((unsigned char)r[2])) {
            char hex[3] = {r[1], r[2], 0};
            *w++ = (char)strtol(hex, nullptr, 16);
            r += 3;
        } else {
            *w++ = *r++;
        }
    }
    *w = '\0';
}

static void form_get(const char *body, const char *key, char *out, int out_len) {
    out[0] = '\0';
    if (!body || !key || out_len <= 0) return;
    int klen = (int)strlen(key);
    const char *p = body;
    while (*p) {
        if (strncmp(p, key, klen) == 0 && p[klen] == '=') {
            p += klen + 1;
            int i = 0;
            while (*p && *p != '&' && i < out_len - 1) out[i++] = *p++;
            out[i] = '\0';
            url_decode(out);
            return;
        }
        while (*p && *p != '&') p++;
        if (*p == '&') p++;
    }
}

static void http_send(int fd, const char *status, const char *type, const char *body) {
    char hdr[200];
    int blen = body ? (int)strlen(body) : 0;
    int n = snprintf(hdr, sizeof(hdr),
                     "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                     "Connection: close\r\nCache-Control: no-store\r\n\r\n",
                     status, type, blen);
    if (n > 0) send(fd, hdr, n, 0);
    if (blen > 0) send(fd, body, blen, 0);
}

static void json_escape(const uint8_t *src, char *out, int out_len) {
    int j = 0;
    for (int i = 0; src[i] && j < out_len - 1; ++i) {
        unsigned char c = src[i];
        if (c < 0x20 || c == '"' || c == '\\') continue;
        out[j++] = (char)c;
    }
    out[j] = '\0';
}

static void run_fresh_scan_json(char *out, int out_len) {
    snprintf(out, out_len, "[]");
    wifi_mode_t prev_mode = WIFI_MODE_AP;
    esp_wifi_get_mode(&prev_mode);
    bool switched = false;
    if (prev_mode == WIFI_MODE_AP) {
        if (esp_wifi_set_mode(WIFI_MODE_APSTA) == ESP_OK) {
            switched = true;
            vTaskDelay(pdMS_TO_TICKS(80));
        }
    }

    wifi_scan_config_t cfg = {};
    cfg.scan_type = WIFI_SCAN_TYPE_ACTIVE;
    cfg.scan_time.active.min = 60;
    cfg.scan_time.active.max = 120;
    if (esp_wifi_scan_start(&cfg, true) == ESP_OK) {
        wifi_ap_record_t *rec = (wifi_ap_record_t *)heap_caps_malloc(12 * sizeof(wifi_ap_record_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!rec) rec = (wifi_ap_record_t *)malloc(12 * sizeof(wifi_ap_record_t));
        uint16_t n = 12;
        if (rec && esp_wifi_scan_get_ap_records(&n, rec) == ESP_OK) {
            int used = snprintf(out, out_len, "[");
            int added = 0;
            for (int i = 0; i < (int)n && added < 8 && used < out_len - 48; ++i) {
                if (rec[i].ssid[0] == '\0') continue;
                if (strncmp((const char *)rec[i].ssid, "DeskBot-S3", 10) == 0) continue;
                bool dup = false;
                for (int k = 0; k < i; ++k) {
                    if (strcmp((const char *)rec[k].ssid, (const char *)rec[i].ssid) == 0) {
                        dup = true;
                        break;
                    }
                }
                if (dup) continue;
                char name[33];
                json_escape(rec[i].ssid, name, sizeof(name));
                if (name[0] == '\0') continue;
                int wr = snprintf(out + used, out_len - used, "%s{\"s\":\"%s\",\"r\":%d}",
                                  added ? "," : "", name, (int)rec[i].rssi);
                if (wr < 0 || used + wr >= out_len) break;
                used += wr;
                added++;
            }
            snprintf(out + used, out_len - used, "]");
        }
        esp_wifi_clear_ap_list();
        if (rec) free(rec);
    }

    if (switched) {
        esp_wifi_set_mode(WIFI_MODE_AP);
    }
    portal_set_scan_cache(out);
}

static bool captive_probe(const char *req) {
    return strstr(req, "generate_204") || strstr(req, "gen_204")
        || strstr(req, "hotspot-detect") || strstr(req, "ncsi")
        || strstr(req, "connecttest") || strstr(req, "success.txt")
        || strstr(req, "fwlink") || strstr(req, "canonical.html");
}

static void http_redirect_portal(int fd) {
    const char *hdr =
        "HTTP/1.1 302 Found\r\n"
        "Location: http://192.168.4.1/\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n"
        "Cache-Control: no-store\r\n\r\n";
    send(fd, hdr, strlen(hdr), 0);
}

static void copy_status(int *wst, char *ip, int ip_len, char *diag, int diag_len) {
    if (s_mu) xSemaphoreTake(s_mu, portMAX_DELAY);
    if (wst) *wst = s_wst;
    snprintf(ip, ip_len, "%s", s_ip);
    snprintf(diag, diag_len, "%s", s_diag);
    if (s_mu) xSemaphoreGive(s_mu);
}

static void handle_client(int fd, char *req, size_t req_cap, char *scan_buf, size_t scan_cap) {
    int got = 0;
    struct timeval tv = {};
    tv.tv_sec = 0;
    tv.tv_usec = 800000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    while (got < (int)req_cap - 1) {
        int n = recv(fd, req + got, req_cap - 1 - got, 0);
        if (n <= 0) break;
        got += n;
        req[got] = '\0';
        char *hdr_end = strstr(req, "\r\n\r\n");
        if (!hdr_end) continue;
        int header_len = (int)(hdr_end + 4 - req);
        int content_len = 0;
        const char *cl = strstr(req, "Content-Length:");
        if (!cl) cl = strstr(req, "content-length:");
        if (cl) content_len = atoi(cl + 15);
        if (content_len < 0) content_len = 0;
        if (content_len > 400) content_len = 400;
        if (got >= header_len + content_len) break;
    }
    if (got <= 0) return;
    req[got] = '\0';

    if (strncmp(req, "GET /favicon.ico", 16) == 0) {
        http_send(fd, "204 No Content", "text/plain", "");
        return;
    }

    bool post = (strncmp(req, "POST ", 5) == 0);
    char *body = strstr(req, "\r\n\r\n");
    if (body) body += 4;
    else body = req + got;

    if (post && strstr(req, "POST /wifi")) {
        char ssid[33];
        char pass[65];
        form_get(body, "ssid", ssid, sizeof(ssid));
        form_get(body, "pass", pass, sizeof(pass));
        if (ssid[0] == '\0') {
            http_send(fd, "400 Bad Request", "text/plain; charset=utf-8", "ssid empty");
            return;
        }
        if (s_on_wifi) s_on_wifi(ssid, pass);
        http_send(fd, "200 OK", "text/html; charset=utf-8", PAGE);
        return;
    }

    if (strncmp(req, "GET /scan", 9) == 0) {
        bool want_fresh = (strstr(req, "fresh=1") != nullptr);
        bool have_cache = false;
        if (!want_fresh && s_mu && s_scan_cache) {
            xSemaphoreTake(s_mu, portMAX_DELAY);
            if (s_scan_cache[0] == '[' && s_scan_cache[1] != ']') {
                snprintf(scan_buf, scan_cap, "%s", s_scan_cache);
                have_cache = true;
            }
            xSemaphoreGive(s_mu);
        }
        if (have_cache) {
            http_send(fd, "200 OK", "application/json; charset=utf-8", scan_buf);
        } else if (want_fresh) {
            run_fresh_scan_json(scan_buf, (int)scan_cap);
            http_send(fd, "200 OK", "application/json; charset=utf-8", scan_buf);
        } else {
            http_send(fd, "200 OK", "application/json; charset=utf-8", "[]");
        }
        return;
    }

    if (strncmp(req, "GET /status", 11) == 0) {
        int wst = 0;
        char ip[24];
        char diag[96];
        char json[240];
        copy_status(&wst, ip, sizeof(ip), diag, sizeof(diag));
        snprintf(json, sizeof(json), "{\"wst\":%d,\"ip\":\"%s\",\"msg\":\"%s\"}", wst, ip, diag);
        http_send(fd, "200 OK", "application/json; charset=utf-8", json);
        return;
    }

    if (captive_probe(req)) {
        http_redirect_portal(fd);
        return;
    }

    http_send(fd, "200 OK", "text/html; charset=utf-8", PAGE);
}

// 规范构造 DNS 应答：精确跳过单个 Question (QNAME+QTYPE+QCLASS)，剥离 EDNS0 OPT 附加段，
// 避免 iOS / iPadOS / Android 因畸形 DNS 包报“Wi-Fi 网络异常”而不弹出配网页！
static int dns_reply(const uint8_t *req, int req_len, uint8_t *out, int out_max) {
    if (req_len < 12 || req_len > 300) return -1;
    if (req[2] & 0x80) return -1; // 不是查询
    uint16_t qdcount = (uint16_t)((req[4] << 8) | req[5]);
    if (qdcount == 0) return -1;

    // 定位第一个 Question 结尾（忽略请求中多余的 Additional / EDNS0 OPT）
    int pos = 12;
    while (pos < req_len) {
        uint8_t lab = req[pos];
        if (lab == 0) {
            pos++;
            break;
        }
        if ((lab & 0xC0) == 0xC0) { // 压缩指针
            pos += 2;
            break;
        }
        pos += 1 + lab;
    }
    if (pos + 4 > req_len) return -1;
    uint16_t qtype = (uint16_t)((req[pos] << 8) | req[pos + 1]);
    int qend = pos + 4;
    if (out_max < qend + 16) return -1;

    memcpy(out, req, qend);
    // Flags: QR=1, AA=1, RD=copy, RA=0, RCODE=0 (NOERROR)
    out[2] = (uint8_t)(0x84 | (req[2] & 0x01));
    out[3] = 0x00;
    out[4] = 0x00; out[5] = 0x01; // QDCOUNT = 1
    out[8] = 0x00; out[9] = 0x00; // NSCOUNT = 0
    out[10] = 0x00; out[11] = 0x00; // ARCOUNT = 0

    // 仅对 IPv4 A(1) 或 ANY(255) 返回 192.168.4.1；对 AAAA(28) 返回空 NOERROR 让手机秒切 IPv4
    if (qtype != 1 && qtype != 255) {
        out[6] = 0x00; out[7] = 0x00; // ANCOUNT = 0
        return qend;
    }

    out[6] = 0x00; out[7] = 0x01; // ANCOUNT = 1
    int n = qend;
    out[n++] = 0xC0; out[n++] = 0x0C; // Name pointer -> offset 12
    out[n++] = 0x00; out[n++] = 0x01; // Type A
    out[n++] = 0x00; out[n++] = 0x01; // Class IN
    out[n++] = 0x00; out[n++] = 0x00; out[n++] = 0x00; out[n++] = 0x1E; // TTL 30s
    out[n++] = 0x00; out[n++] = 0x04; // RDLENGTH 4
    memcpy(out + n, AP_IP, 4);
    n += 4;
    return n;
}

static void dns_task(void *arg) {
    (void)arg;
    s_dns_alive = 1;
    int fd = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (fd < 0) {
        s_dns_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(53);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        s_dns_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    struct timeval tv = {};
    tv.tv_sec = 0;
    tv.tv_usec = 400000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    s_dns_fd = fd;

    uint8_t req[300];
    uint8_t resp[320];
    while (s_run) {
        struct sockaddr_in src = {};
        socklen_t slen = sizeof(src);
        int n = recvfrom(fd, req, sizeof(req), 0, (struct sockaddr *)&src, &slen);
        if (n <= 0) continue;
        int rn = dns_reply(req, n, resp, sizeof(resp));
        if (rn > 0) sendto(fd, resp, rn, 0, (struct sockaddr *)&src, slen);
    }
    s_dns_fd = -1;
    close(fd);
    s_dns_alive = 0;
    vTaskDelete(nullptr);
}

static void http_task(void *arg) {
    (void)arg;
    s_http_alive = 1;
    int fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (fd < 0) {
        s_http_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(80);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(fd, 4) != 0) {
        close(fd);
        s_http_alive = 0;
        vTaskDelete(nullptr);
        return;
    }
    s_http_fd = fd;

    constexpr size_t REQ_CAP = 1280;
    constexpr size_t SCAN_CAP = SCAN_CACHE_SIZE;
    char *req = (char *)heap_caps_malloc(REQ_CAP, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    char *scan_buf = (char *)heap_caps_malloc(SCAN_CAP, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!req) req = (char *)malloc(REQ_CAP);
    if (!scan_buf) scan_buf = (char *)malloc(SCAN_CAP);

    while (s_run) {
        fd_set rfds;
        FD_ZERO(&rfds);
        FD_SET(fd, &rfds);
        struct timeval tv = {};
        tv.tv_sec = 0;
        tv.tv_usec = 400000;
        int sel = select(fd + 1, &rfds, nullptr, nullptr, &tv);
        if (sel <= 0 || !s_run) continue;
        int c = accept(fd, nullptr, nullptr);
        if (c < 0) continue;
        if (req && scan_buf) {
            handle_client(c, req, REQ_CAP, scan_buf, SCAN_CAP);
        }
        close(c);
    }
    if (req) free(req);
    if (scan_buf) free(scan_buf);
    s_http_fd = -1;
    close(fd);
    s_http_alive = 0;
    vTaskDelete(nullptr);
}

void portal_set_status(int wifi_state, const char *ip, const char *diag) {
    if (!s_mu) return;
    xSemaphoreTake(s_mu, portMAX_DELAY);
    s_wst = wifi_state;
    snprintf(s_ip, sizeof(s_ip), "%s", ip ? ip : "");
    snprintf(s_diag, sizeof(s_diag), "%s", diag ? diag : "");
    for (char *p = s_diag; *p; ++p) {
        if (*p == '"' || *p == '\\') *p = '\'';
    }
    xSemaphoreGive(s_mu);
}

void portal_set_scan_cache(const char *json) {
    if (!s_mu) s_mu = xSemaphoreCreateMutex();
    if (!s_scan_cache) {
        s_scan_cache = (char *)heap_caps_malloc(SCAN_CACHE_SIZE, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_scan_cache) s_scan_cache = (char *)malloc(SCAN_CACHE_SIZE);
    }
    if (!s_scan_cache) return;
    xSemaphoreTake(s_mu, portMAX_DELAY);
    snprintf(s_scan_cache, SCAN_CACHE_SIZE, "%s", json ? json : "[]");
    xSemaphoreGive(s_mu);
}

void portal_start(PortalWifiCallback on_wifi) {
    if (s_run) return;
    s_on_wifi = on_wifi;
    if (!s_mu) s_mu = xSemaphoreCreateMutex();
    s_run = true;
    // 两个任务均不写 Flash/NVS（配网回调只写内存队列交由 app_main 处理），栈放 PSRAM 省出 11KB 内部 DRAM!
    if (xTaskCreatePinnedToCoreWithCaps(dns_task, "prov_dns", 4096, nullptr, 4, nullptr, 0,
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT) != pdPASS) {
        xTaskCreate(dns_task, "prov_dns", 3072, nullptr, 4, nullptr);
    }
    if (xTaskCreatePinnedToCoreWithCaps(http_task, "prov_http", 6144, nullptr, 4, nullptr, 0,
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT) != pdPASS) {
        xTaskCreate(http_task, "prov_http", 4096, nullptr, 4, nullptr);
    }
}

void portal_stop() {
    if (!s_run && !s_dns_alive && !s_http_alive) return;
    s_run = false;
    if (s_dns_fd >= 0) shutdown(s_dns_fd, SHUT_RDWR);
    if (s_http_fd >= 0) shutdown(s_http_fd, SHUT_RDWR);
    for (int i = 0; i < 40 && (s_dns_alive || s_http_alive); ++i) {
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
