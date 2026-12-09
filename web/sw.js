self.addEventListener("push", (event) => {
  if (!event.data) return;
  const data = event.data.json();
  event.waitUntil(self.registration.showNotification(data.title, {
    body: "打开控制台查看任务",
    icon: "/icon.png",
    tag: data.task + data.title,
    data: { url: "/?task=" + encodeURIComponent(data.task) +
      (data.device ? "&device=" + encodeURIComponent(data.device) : "") }
  }));
});
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(clients.openWindow(event.notification.data.url));
});
