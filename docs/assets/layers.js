// Moves the home page's landscape planes at different speeds as the page scrolls.
const scene = document.querySelector(".scene");
const planes = [...scene.querySelectorAll("img")];
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const mobile = matchMedia("(max-width: 800px)");
let pending = false;
function paint() {
    pending = false;
    // On phones the picture sits below the text, so it starts moving later.
    const start = mobile.matches ? scene.offsetTop * 0.82 : 0;
    const distance = Math.max(0, Math.min(scene.clientHeight, scrollY - start));
    // Sky, range, foothills, tower: the farther away, the more it lags the page.
    const rates = mobile.matches ? [0.52, 0.31, 0.15, 0.03] : [0.7, 0.4, 0.21, 0.06];
    planes.forEach((plane, i) => {
        plane.style.transform = reduced.matches
            ? ""
            : `translate3d(0, ${distance * rates[i]}px, 0)`;
    });
}
function schedule() {
    if (!pending) requestAnimationFrame(paint);
    pending = true;
}
addEventListener("scroll", schedule, { passive: true });
new ResizeObserver(schedule).observe(scene);
reduced.addEventListener("change", schedule);
paint();
