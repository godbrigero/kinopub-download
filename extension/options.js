const field = (id) => document.getElementById(id);
const status = (text) => (field("status").textContent = text);

async function showWorker() {
  try {
    const worker = await KPWorker.health();
    field("parallel").value = worker.max_parallel;
    field("parallel").disabled = false;
    status(`Worker is running. Videos are saved in ${worker.downloads_dir}`);
  } catch (error) {
    field("parallel").disabled = true;
    status(error.message);
  }
}

async function start() {
  const settings = await KPWorker.settings();
  for (const id of ["notifications", "pageButtons"]) {
    field(id).checked = settings[id];
    field(id).addEventListener("change", () => chrome.storage.sync.set({ [id]: field(id).checked }));
  }
  field("workerHttpUrl").value = settings.workerHttpUrl;
  field("workerHttpUrl").addEventListener("change", async () => {
    const value = field("workerHttpUrl").value.trim() || KPWorker.DEFAULTS.workerHttpUrl;
    if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?\/?$/.test(value)) {
      status("The address must look like http://127.0.0.1:8767");
      return;
    }
    field("workerHttpUrl").value = value;
    await chrome.storage.sync.set({ workerHttpUrl: value });
    await showWorker();
  });
  field("parallel").addEventListener("change", async () => {
    try {
      await KPWorker.setParallel(Number(field("parallel").value));
    } catch (error) {
      status(error.message);
    }
  });
  await showWorker();
}

start();
