(function () {
    let pending = null;

    window.showDepartmentBirthdays = function (info) {
        pending = info || null;
        return "";
    };
    window.showBirthdayFireworks = function () {};
    window.hideBirthdayFireworks = function () {};

    function boot() {
    const canvas = document.getElementById("birthday-canvas");
    const badge = document.getElementById("today-badge");
    const todayLabel = document.getElementById("today-label");
    const todayValue = document.getElementById("today-value");
    if (!canvas || !badge || !todayValue) return;

    const savedLabel = todayLabel ? todayLabel.textContent : "";
    const savedValue = todayValue.textContent;
    const placeholder = badge.dataset.placeholder === "1";

    const ctx = canvas.getContext("2d");
    const colors = ["#f58220", "#ffd56a", "#ffffff", "#7ec8ff", "#ff6b9a", "#ffe08a"];
    let particles = [];
    let rockets = [];
    let raf = 0;
    let activeName = "";
    let stopAt = 0;

    function resize() {
        canvas.width = Math.max(window.innerWidth, 1);
        canvas.height = Math.max(window.innerHeight, 1);
    }

    function burst(x, y, color) {
        const count = 42;
        for (let i = 0; i < count; i += 1) {
            const angle = (Math.PI * 2 * i) / count + Math.random() * 0.18;
            const speed = 1.2 + Math.random() * 3.1;
            particles.push({
                x: x,
                y: y,
                vx: Math.cos(angle) * speed,
                vy: Math.sin(angle) * speed,
                life: 1,
                decay: 0.01 + Math.random() * 0.012,
                color: color,
                size: 1.4 + Math.random() * 1.8,
            });
        }
    }

    function launch() {
        rockets.push({
            x: canvas.width * (0.12 + Math.random() * 0.76),
            y: canvas.height + 6,
            vx: -0.7 + Math.random() * 1.4,
            vy: -(6.2 + Math.random() * 2.8),
            color: colors[Math.floor(Math.random() * colors.length)],
            target: canvas.height * (0.16 + Math.random() * 0.36),
        });
    }

    function finish() {
        cancelAnimationFrame(raf);
        raf = 0;
        particles = [];
        rockets = [];
        canvas.hidden = true;
        if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    }

    function frame(now) {
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.globalCompositeOperation = "lighter";
        if (now < stopAt && Math.random() < 0.09) launch();

        rockets = rockets.filter((rocket) => {
            rocket.x += rocket.vx;
            rocket.y += rocket.vy;
            rocket.vy += 0.045;
            ctx.fillStyle = rocket.color;
            ctx.beginPath();
            ctx.arc(rocket.x, rocket.y, 2.2, 0, Math.PI * 2);
            ctx.fill();
            if (rocket.vy >= 0 || rocket.y <= rocket.target) {
                burst(rocket.x, rocket.y, rocket.color);
                return false;
            }
            return rocket.y < canvas.height + 20;
        });

        particles = particles.filter((spark) => {
            spark.x += spark.vx;
            spark.y += spark.vy;
            spark.vy += 0.028;
            spark.vx *= 0.992;
            spark.life -= spark.decay;
            if (spark.life <= 0) return false;
            ctx.globalAlpha = Math.max(spark.life, 0);
            ctx.fillStyle = spark.color;
            ctx.beginPath();
            ctx.arc(spark.x, spark.y, spark.size, 0, Math.PI * 2);
            ctx.fill();
            ctx.globalAlpha = 1;
            return true;
        });

        if (now < stopAt || particles.length || rockets.length) {
            raf = requestAnimationFrame(frame);
        } else {
            finish();
        }
    }

    function joinNames(names) {
        if (names.length <= 1) return names[0] || "";
        if (names.length === 2) return names[0] + " and " + names[1];
        return names.slice(0, -1).join(", ") + ", and " + names[names.length - 1];
    }

    function birthdayNotice(name, birthdayToday, colleagues) {
        const others = (colleagues || []).map(function (item) {
            return String(item || "").trim();
        }).filter(Boolean);
        if (birthdayToday && others.length === 1) {
            return "Happy Birthday, " + name + ". " + others[0] + " also has a birthday today.";
        }
        if (birthdayToday && others.length > 1) {
            return "Happy Birthday, " + name + ". " + joinNames(others) + " also have birthdays today.";
        }
        if (birthdayToday) return "Happy Birthday, " + name;
        if (others.length === 1) return "Today is " + others[0] + "'s birthday";
        if (others.length > 1) return "Birthdays in your department today: " + joinNames(others);
        return "";
    }

    window.showDepartmentBirthdays = function (info) {
        const name = String((info && info.name) || "").trim();
        const notice = birthdayNotice(name, !!(info && info.birthdayToday), info && info.colleagues);
        if (!notice) {
            window.hideBirthdayFireworks();
            return "";
        }
        window.showBirthdayFireworks(notice);
        return notice;
    };

    function showBirthdayMessage(label) {
        todayValue.textContent = label;
        if (todayLabel) todayLabel.hidden = true;
        badge.hidden = false;
        badge.classList.add("is-birthday");
    }

    function restoreDateBadge() {
        badge.classList.remove("is-birthday");
        if (placeholder) {
            badge.hidden = true;
            todayValue.textContent = "";
            return;
        }
        todayValue.textContent = savedValue;
        if (todayLabel) {
            todayLabel.hidden = false;
            todayLabel.textContent = savedLabel;
        }
    }

    window.showBirthdayFireworks = function (name) {
        const label = String(name || "").trim();
        if (!label || activeName === label) return;
        activeName = label;
        showBirthdayMessage(label);
        const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        if (reduce) return;
        resize();
        canvas.hidden = false;
        particles = [];
        rockets = [];
        stopAt = performance.now() + 9000;
        cancelAnimationFrame(raf);
        launch();
        launch();
        raf = requestAnimationFrame(frame);
    };

    window.hideBirthdayFireworks = function () {
        if (!activeName && canvas.hidden && !badge.classList.contains("is-birthday")) return;
        activeName = "";
        restoreDateBadge();
        finish();
    };

    window.addEventListener("resize", function () {
        if (!canvas.hidden) resize();
    });

    if (pending) window.showDepartmentBirthdays(pending);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
