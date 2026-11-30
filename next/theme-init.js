try {
  if (JSON.parse(localStorage.getItem("viz.theme")) === "light") {
    document.documentElement.dataset.theme = "light";
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", "#fafafb");
  }
} catch {}
