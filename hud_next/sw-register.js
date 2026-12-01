try {
  if ((location.protocol === "https:" || location.hostname === "127.0.0.1" || location.hostname === "localhost") && "serviceWorker" in navigator) {
    navigator.serviceWorker.register("sw.js").catch(function () {});
  }
} catch (e) {}
