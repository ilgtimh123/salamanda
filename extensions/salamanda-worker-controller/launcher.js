document.querySelector("#open").addEventListener("click", async () => {
  await chrome.runtime.openOptionsPage();
  window.close();
});
