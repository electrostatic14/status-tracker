const toggles = document.querySelectorAll(".menu-toggle, .nav-more");
const sidebar = document.getElementById("navigation");
if (sidebar) {
  function setMenu(open) {
    toggles.forEach((button) => button.setAttribute("aria-expanded", String(open)));
    sidebar.classList.toggle("open", open);
  }
  toggles.forEach((button) => button.addEventListener("click", () => {
    setMenu(button.getAttribute("aria-expanded") !== "true");
  }));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && sidebar.classList.contains("open")) {
      setMenu(false);
      toggles[0].focus();
    }
  });
}
