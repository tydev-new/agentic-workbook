/**
 * HTTPS static server for sideloading the task pane at https://localhost:3000.
 * Certificates land in the repo .certs directory, which is gitignored.
 */

const https = require("https");
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");

const root = path.join(__dirname, "..");
const certDir = path.join(root, "..", ".certs");
const port = Number(process.env.PORT || 3000);

const types = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".xml": "application/xml",
  ".png": "image/png",
  ".json": "application/json",
};

function ensureCerts() {
  const key = path.join(certDir, "localhost.key");
  const cert = path.join(certDir, "localhost.crt");
  if (fs.existsSync(key) && fs.existsSync(cert)) return { key, cert };
  fs.mkdirSync(certDir, { recursive: true });
  execFileSync("openssl", [
    "req",
    "-x509",
    "-newkey",
    "rsa:2048",
    "-keyout",
    key,
    "-out",
    cert,
    "-days",
    "365",
    "-nodes",
    "-subj",
    "/CN=localhost",
  ]);
  return { key, cert };
}

function send(res, status, body, type) {
  res.writeHead(status, { "Content-Type": type || "text/plain; charset=utf-8" });
  res.end(body);
}

const certs = ensureCerts();
const server = https.createServer(
  { key: fs.readFileSync(certs.key), cert: fs.readFileSync(certs.cert) },
  (req, res) => {
    const url = new URL(req.url || "/", "https://localhost");
    let pathname = decodeURIComponent(url.pathname);
    if (pathname === "/") pathname = "/taskpane.html";
    const file = path.normalize(path.join(root, pathname));
    if (!file.startsWith(root)) {
      send(res, 403, "Forbidden");
      return;
    }
    fs.readFile(file, (err, data) => {
      if (err) {
        send(res, 404, "Not found");
        return;
      }
      send(res, 200, data, types[path.extname(file)] || "application/octet-stream");
    });
  }
);

server.listen(port, "127.0.0.1", () => {
  console.log("AgenticWorkbook task pane at https://localhost:" + port + "/taskpane.html");
});
