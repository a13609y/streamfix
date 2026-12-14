// codex-shim: 只做一件事——用 reqwest + rustls 把请求发到上游，
// 让 TLS / HTTP2 指纹与 Codex CLI（同样是 reqwest + rustls + hyper）一致。
use std::env;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::thread;
use std::time::Duration;

fn main() {
    let bind = env::var("BIND").unwrap_or_else(|_| "127.0.0.1".into());
    let port = env::var("PORT").unwrap_or_else(|_| "8811".into());
    let upstream = env::var("UPSTREAM").unwrap_or_else(|_| "https://openminds.one".into());
    let upstream = upstream.trim_end_matches('/').to_string();

    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(900))
        .connect_timeout(Duration::from_secs(20))
        .build()
        .expect("build client");

    let addr = format!("{}:{}", bind, port);
    let listener = TcpListener::bind(&addr).expect("bind");
    println!("codex-shim listening {} -> {}", addr, upstream);

    for stream in listener.incoming() {
        match stream {
            Ok(s) => {
                let up = upstream.clone();
                let cl = client.clone();
                thread::spawn(move || {
                    if let Err(e) = handle(s, &up, &cl) {
                        eprintln!("conn error: {}", e);
                    }
                });
            }
            Err(e) => eprintln!("accept error: {}", e),
        }
    }
}

fn find(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}

fn read_request(stream: &mut TcpStream) -> std::io::Result<(String, String, Vec<(String, String)>, Vec<u8>)> {
    let mut buf: Vec<u8> = Vec::new();
    let mut tmp = [0u8; 16384];
    loop {
        if let Some(pos) = find(&buf, b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&buf[..pos]).to_string();
            let mut body = buf[pos + 4..].to_vec();
            let mut lines = head.lines();
            let reqline = lines.next().unwrap_or("").to_string();
            let mut parts = reqline.split_whitespace();
            let method = parts.next().unwrap_or("POST").to_string();
            let path = parts.next().unwrap_or("/").to_string();
            let mut headers: Vec<(String, String)> = Vec::new();
            let mut clen: usize = 0;
            for line in lines {
                if let Some((k, v)) = line.split_once(':') {
                    let k = k.trim().to_string();
                    let v = v.trim().to_string();
                    if k.eq_ignore_ascii_case("content-length") {
                        clen = v.parse().unwrap_or(0);
                    }
                    headers.push((k, v));
                }
            }
            while body.len() < clen {
                let n = stream.read(&mut tmp)?;
                if n == 0 {
                    break;
                }
                body.extend_from_slice(&tmp[..n]);
            }
            body.truncate(clen);
            return Ok((method, path, headers, body));
        }
        let n = stream.read(&mut tmp)?;
        if n == 0 {
            return Err(std::io::Error::new(std::io::ErrorKind::UnexpectedEof, "eof"));
        }
        buf.extend_from_slice(&tmp[..n]);
        if buf.len() > 64 * 1024 * 1024 {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidData, "request too large"));
        }
    }
}

fn handle(mut stream: TcpStream, upstream: &str, client: &reqwest::blocking::Client) -> std::io::Result<()> {
    let (method, path, headers, body) = read_request(&mut stream)?;

    if method == "GET" && (path == "/" || path.starts_with("/health")) {
        let out = b"{\"ok\":true,\"shim\":\"codex-shim\",\"tls\":\"rustls\"}";
        stream.write_all(
            format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                out.len()
            )
            .as_bytes(),
        )?;
        stream.write_all(out)?;
        return Ok(());
    }

    let url = format!("{}{}", upstream, path);
    let mut req = client.request(
        reqwest::Method::from_bytes(method.as_bytes()).unwrap_or(reqwest::Method::POST),
        &url,
    );

    for (k, v) in &headers {
        let lk = k.to_ascii_lowercase();
        if matches!(lk.as_str(), "host" | "content-length" | "connection" | "accept-encoding" | "te" | "upgrade") {
            continue;
        }
        req = req.header(k.as_str(), v.as_str());
    }
    if !body.is_empty() {
        req = req.body(body);
    }

    let resp = match req.send() {
        Ok(r) => r,
        Err(e) => {
            let msg = format!("{{\"error\":{{\"message\":\"shim upstream error: {}\"}}}}", e);
            stream.write_all(
                format!(
                    "HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                    msg.len(),
                    msg
                )
                .as_bytes(),
            )?;
            return Ok(());
        }
    };

    let status = resp.status();
    let reason = status.canonical_reason().unwrap_or("OK");
    let ctype = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("application/json")
        .to_string();

    let mut head = format!("HTTP/1.1 {} {}\r\nContent-Type: {}\r\nTransfer-Encoding: chunked\r\n", status.as_u16(), reason, ctype);
    if let Some(v) = resp.headers().get("x-request-id").and_then(|v| v.to_str().ok()) {
        head.push_str(&format!("x-request-id: {}\r\n", v));
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes())?;
    stream.flush()?;

    let mut resp = resp;
    let mut buf = [0u8; 16384];
    loop {
        match resp.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                stream.write_all(format!("{:x}\r\n", n).as_bytes())?;
                stream.write_all(&buf[..n])?;
                stream.write_all(b"\r\n")?;
                stream.flush()?;
            }
            Err(e) => {
                eprintln!("read body error: {}", e);
                break;
            }
        }
    }
    stream.write_all(b"0\r\n\r\n")?;
    stream.flush()?;
    Ok(())
}
