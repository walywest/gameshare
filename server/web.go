package main

import (
	_ "embed"
	"net/http"
)

// The homelab page: services, updates, and whatever the services add. It's
// built into the binary so it always matches the API it talks to.
//
//go:embed web/index.html
var pageHTML []byte

func handlePage(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Write(pageHTML)
}

// The phone app (phone/publish.sh puts it there): /app is the short link to type on a phone.
const (
	phoneAPK = "Phone/homelab-node.apk"
	apkType  = "application/vnd.android.package-archive"
)

func handleApp(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	http.Redirect(w, r, "/dl?path="+phoneAPK, http.StatusFound)
}
