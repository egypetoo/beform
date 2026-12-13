(function () {
    var START_MONTH = 11;
    var START_DAY = 13;
    var END_MONTH = 0;
    var END_DAY = 7;

    function inSeason(date) {
        var month = date.getMonth();
        var day = date.getDate();
        if (month === START_MONTH && day >= START_DAY) return true;
        if (month === END_MONTH && day <= END_DAY) return true;
        return false;
    }

    function celebrationYear(date) {
        return date.getMonth() === START_MONTH ? date.getFullYear() + 1 : date.getFullYear();
    }

    function boot() {
        var today = new Date();
        if (!inSeason(today)) return;

        var canvas = document.getElementById("newyear-canvas");
        if (!canvas) return;

        document.body.classList.add("season-newyear");
        if (!introAlreadyShown()) showIntro(celebrationYear(today));

        if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

        var ctx = canvas.getContext("2d");
        if (!ctx) return;

        var colors = ["#ffd56a", "#fff6d0", "#f58220", "#ffffff", "#ff9ec4", "#9ad7ff"];
        var lightColors = ["#b45309", "#c2410c", "#9a3412", "#be185d", "#1d4ed8", "#a16207"];
        var kinds = ["burst", "burst", "ring", "willow"];
        var particles = [];
        var rockets = [];
        var stars = [];
        var raf = 0;
        var running = false;
        var nextLaunch = 0;
        var openedAt = 0;
        var width = 1;
        var height = 1;

        function resize() {
            var dpr = Math.min(window.devicePixelRatio || 1, 2);
            width = Math.max(window.innerWidth, 1);
            height = Math.max(window.innerHeight, 1);
            canvas.width = Math.floor(width * dpr);
            canvas.height = Math.floor(height * dpr);
            canvas.style.width = width + "px";
            canvas.style.height = height + "px";
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            if (!stars.length) seedStars();
        }

        function seedStars() {
            stars = [];
            var count = Math.round(width / 28);
            for (var i = 0; i < count; i += 1) {
                stars.push({
                    x: Math.random() * width,
                    y: Math.random() * height * 0.55,
                    size: 0.6 + Math.random() * 1.3,
                    phase: Math.random() * Math.PI * 2,
                });
            }
        }

        function paintColor(color, light) {
            if (!light) return color;
            var index = colors.indexOf(color);
            return index >= 0 ? lightColors[index] : "#c2410c";
        }

        function burst(x, y, color, kind, power) {
            var scale = power || 1;
            var count = Math.round((kind === "ring" ? 28 : kind === "willow" ? 36 : 52) * scale);
            for (var i = 0; i < count; i += 1) {
                var angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.2;
                var speed = (kind === "ring"
                    ? 2.4 + Math.random() * 0.55
                    : 1.15 + Math.random() * (kind === "willow" ? 2.4 : 3.6)) * (0.82 + scale * 0.28);
                particles.push({
                    x: x,
                    y: y,
                    px: x,
                    py: y,
                    vx: Math.cos(angle) * speed,
                    vy: Math.sin(angle) * speed * (kind === "willow" ? 0.7 : 1),
                    life: 1,
                    decay: kind === "willow" ? 0.005 + Math.random() * 0.0045 : 0.0075 + Math.random() * 0.009,
                    color: color,
                    size: kind === "ring" ? 1.6 : 1.5 + Math.random() * 1.5,
                    gravity: kind === "willow" ? 0.04 : 0.016,
                    star: i % 7 === 0,
                });
            }
            particles.push({
                x: x,
                y: y,
                px: x,
                py: y,
                vx: 0,
                vy: 0,
                life: 1,
                decay: 0.045,
                color: color,
                size: 16,
                gravity: 0,
                flash: true,
            });
        }

        function coversForm(x, y) {
            return y > height * 0.34 && x > width * 0.08 && x < width * 0.92;
        }

        function launch() {
            var fromLeft = Math.random() < 0.5;
            rockets.push({
                x: fromLeft ? width * (0.02 + Math.random() * 0.28) : width * (0.7 + Math.random() * 0.28),
                y: height * (0.22 + Math.random() * 0.1),
                vx: (fromLeft ? 1 : -1) * (0.35 + Math.random() * 0.9),
                vy: -(3.4 + Math.random() * 2.1),
                color: colors[Math.floor(Math.random() * colors.length)],
                target: height * (0.03 + Math.random() * 0.14),
                kind: kinds[Math.floor(Math.random() * kinds.length)],
                trail: [],
            });
        }

        function frame(now) {
            if (!running) return;
            var light = document.documentElement.getAttribute("data-theme") === "light";
            var opening = now - openedAt < 4400;
            ctx.clearRect(0, 0, width, height);
            ctx.globalCompositeOperation = light ? "source-over" : "lighter";

            if (!light) {
                stars.forEach(function (star) {
                    var twinkle = 0.25 + Math.abs(Math.sin(now / 700 + star.phase)) * 0.75;
                    ctx.globalAlpha = twinkle * 0.55;
                    ctx.fillStyle = "#fff6d8";
                    ctx.beginPath();
                    ctx.arc(star.x, star.y, star.size, 0, Math.PI * 2);
                    ctx.fill();
                });
            }

            if (now >= nextLaunch && particles.length < (opening ? 720 : 460)) {
                launch();
                if (opening) {
                    launch();
                    launch();
                } else if (Math.random() < 0.28) {
                    launch();
                }
                nextLaunch = now + (opening ? 260 : 980) + Math.random() * (opening ? 220 : 1200);
            }

            rockets = rockets.filter(function (rocket) {
                rocket.trail.push({ x: rocket.x, y: rocket.y });
                if (rocket.trail.length > 10) rocket.trail.shift();
                rocket.x += rocket.vx;
                rocket.y += rocket.vy;
                rocket.vy += 0.038;

                rocket.trail.forEach(function (point, index) {
                    ctx.globalAlpha = ((index + 1) / rocket.trail.length) * (light ? 0.7 : 0.9);
                    ctx.fillStyle = rocket.color;
                    ctx.beginPath();
                    ctx.arc(point.x, point.y, 1.5, 0, Math.PI * 2);
                    ctx.fill();
                });
                ctx.globalAlpha = 1;
                ctx.fillStyle = light ? "#fffaf0" : "#fffaf0";
                ctx.beginPath();
                ctx.arc(rocket.x, rocket.y, 2.2, 0, Math.PI * 2);
                ctx.fill();

                if (rocket.vy >= -0.35 || rocket.y <= rocket.target || coversForm(rocket.x, rocket.y)) {
                    if (!coversForm(rocket.x, rocket.y)) burst(rocket.x, rocket.y, rocket.color, rocket.kind);
                    return false;
                }
                return rocket.y > -20;
            });

            particles = particles.filter(function (spark) {
                spark.px = spark.x;
                spark.py = spark.y;
                if (!spark.flash) {
                    spark.x += spark.vx;
                    spark.y += spark.vy;
                    spark.vy += spark.gravity;
                    spark.vx *= 0.99;
                }
                spark.life -= spark.decay;
                if (spark.life <= 0 || coversForm(spark.x, spark.y)) return false;
                var color = paintColor(spark.color, light);
                var alpha = Math.max(spark.life, 0);
                ctx.globalAlpha = spark.flash ? alpha * 0.45 : alpha;
                ctx.strokeStyle = color;
                ctx.fillStyle = color;
                ctx.lineWidth = Math.max(spark.size * 0.55, 1.1);
                ctx.lineCap = "round";
                if (spark.flash) {
                    ctx.beginPath();
                    ctx.arc(spark.x, spark.y, spark.size * spark.life, 0, Math.PI * 2);
                    ctx.fill();
                    return true;
                }
                ctx.beginPath();
                ctx.moveTo(spark.px, spark.py);
                ctx.lineTo(spark.x, spark.y);
                ctx.stroke();
                if (spark.star) {
                    var arm = 3.2 + spark.life * 2.4;
                    ctx.beginPath();
                    ctx.moveTo(spark.x - arm, spark.y);
                    ctx.lineTo(spark.x + arm, spark.y);
                    ctx.moveTo(spark.x, spark.y - arm);
                    ctx.lineTo(spark.x, spark.y + arm);
                    ctx.stroke();
                }
                return true;
            });

            ctx.globalAlpha = 1;
            raf = requestAnimationFrame(frame);
        }

        function openingSalvo() {
            [0.16, 0.34, 0.5, 0.66, 0.84].forEach(function (spot, index) {
                window.setTimeout(function () {
                    if (!running) return;
                    burst(
                        width * spot,
                        height * (0.06 + (index % 3) * 0.045),
                        colors[index % colors.length],
                        index % 2 ? "ring" : "burst",
                        1.45
                    );
                }, index * 160);
            });
        }

        function start() {
            if (running) return;
            running = true;
            canvas.hidden = false;
            resize();
            if (!openedAt) {
                openedAt = performance.now();
                nextLaunch = openedAt;
                openingSalvo();
            }
            raf = requestAnimationFrame(frame);
        }

        function stop() {
            running = false;
            cancelAnimationFrame(raf);
            ctx.clearRect(0, 0, width, height);
        }

        document.addEventListener("visibilitychange", function () {
            if (document.hidden) stop();
            else start();
        });

        window.addEventListener("resize", function () {
            stars = [];
            if (running) resize();
        });

        start();
    }

    function introAlreadyShown() {
        try {
            return sessionStorage.getItem("be-newyear-intro") === "1";
        } catch (err) {
            return false;
        }
    }

    function markIntroShown() {
        try {
            sessionStorage.setItem("be-newyear-intro", "1");
        } catch (err) {}
    }

    function fillLetters(parent, text, indexStart) {
        var index = indexStart;
        for (var i = 0; i < text.length; i += 1) {
            var span = document.createElement("span");
            if (text.charAt(i) === " ") {
                span.className = "is-space";
                span.textContent = "\u00a0";
            } else {
                span.style.setProperty("--d", String(index));
                span.textContent = text.charAt(i);
                index += 1;
            }
            parent.appendChild(span);
        }
        return index;
    }

    function showIntro(year) {
        var intro = document.createElement("div");
        intro.className = "newyear__intro";
        intro.setAttribute("role", "status");
        intro.setAttribute("aria-label", "Happy New Year " + year + ". Be Group Family");
        markIntroShown();
        var line = document.createElement("p");
        line.className = "newyear__intro-line";
        line.setAttribute("aria-hidden", "true");
        var yearLine = document.createElement("p");
        yearLine.className = "newyear__intro-year";
        yearLine.setAttribute("aria-hidden", "true");
        var next = fillLetters(line, "Happy New Year", 0);
        next = fillLetters(yearLine, String(year), next);
        var family = document.createElement("p");
        family.className = "newyear__intro-family";
        family.setAttribute("aria-hidden", "true");
        fillLetters(family, "Be Group Family", next);
        intro.appendChild(line);
        intro.appendChild(yearLine);
        intro.appendChild(family);
        document.body.appendChild(intro);

        function removeIntro() {
            if (intro.parentNode) intro.parentNode.removeChild(intro);
        }

        if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
            window.setTimeout(removeIntro, 2200);
            return;
        }
        intro.addEventListener("animationend", function (event) {
            if (event.target === intro) removeIntro();
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
