(function () {
  "use strict";

  var STOPS = window.TOUR_STOPS;
  // The page's own title and strapline come from the data, so the engine's
  // index.html carries no trip of its own.
  (function (meta) {
    if (!meta) return;
    if (meta.pageTitle) document.title = meta.pageTitle;
    var h1 = document.querySelector("header h1"), sub = document.querySelector("header p");
    if (h1 && meta.title) h1.textContent = meta.title;
    if (sub && meta.subtitle) sub.textContent = meta.subtitle;
  })(window.TOUR_META);
  var RAWLEGS = window.TOUR_LEGS || [];
  var PATCH_DEFS = window.TOUR_PATCHES || [];
  var globeCanvas = document.getElementById("globe");
  var starsCanvas = document.getElementById("stars");
  var terraCanvas = document.getElementById("terra");
  var card = document.getElementById("card");
  var timeline = document.getElementById("timeline");
  var btnPlay = document.getElementById("btn-play");
  var btnPrev = document.getElementById("btn-prev");
  var btnNext = document.getElementById("btn-next");

  var ctx = globeCanvas.getContext("2d");
  var DPR = Math.min(window.devicePixelRatio || 1, 2);
  var W = 0, H = 0, R = 0, CX = 0, CY = 0;

  var projection = d3.geoOrthographic().clipAngle(90);
  var geoPath = d3.geoPath(projection, ctx);
  var graticule = d3.geoGraticule().step([20, 20])();
  var SPHERE = { type: "Sphere" };

  var land = null;
  var active = 0;
  var activeCity = null;      // index into STOPS[active].cities when a town card is open
  var playing = false;        // United-map style: explore freely, tour is opt-in
  var flying = false;
  var zoomBoost = 1;          // extra zoom applied when parked on a stop
  var flightHead = null;      // [lon,lat] of the vehicle while flying
  var flightAngle = 0;        // screen-space course of the vehicle
  var flightMode = "fly";
  var idleSpin = true;        // slow ambient rotation until first interaction
  var advanceTimer = null;
  var CARD_MS = 14000; // it's a journey — linger long enough to read + browse photos
  var CITY_MS = 9000;  // town cards are lighter — a shorter linger
  var LINGER_MS = 1100; // hold on the zoomed-in view a beat before the card slides in
  var cardTimer = null;

  // crisp vector icons (no emoji, no glow)
  var ICON_PLANE = new Path2D("M21 16v-2l-8-5V3.5c0-.83-.67-1.5-1.5-1.5S10 2.67 10 3.5V9l-8 5v2l8-2.5V19l-2 1.5V22l3.5-1 3.5 1v-1.5L13 19v-5.5l8 2.5z");
  var ICON_BOAT = new Path2D("M12 2 L12 12.6 L4.6 12.6 Z M13.6 5 L13.6 12.6 L20 12.6 Z M3.4 14.6 L20.6 14.6 L18.2 19 L5.8 19 Z");
  var MODE_GLYPH = { fly: "✈", ferry: "⛴", sail: "⛵" };

  function drawIcon(path, x, y, size, rot, fill) {
    ctx.save();
    ctx.translate(x, y);
    if (rot) ctx.rotate(rot);
    var k = size / 24;
    ctx.scale(k, k);
    ctx.translate(-12, -12);
    ctx.fillStyle = fill;
    ctx.fill(path);
    ctx.restore();
  }

  // the sample legs, pre-sampled into points
  var LEGS = RAWLEGS.map(function (l) {
    var pts = [];
    for (var i = 0; i < l.pts.length - 1; i++) {
      var ip = d3.geoInterpolate(l.pts[i], l.pts[i + 1]);
      var d = d3.geoDistance(l.pts[i], l.pts[i + 1]);
      var n = Math.max(8, Math.ceil(d * 60));
      for (var s = (i === 0 ? 0 : 1); s <= n; s++) pts.push(ip(s / n));
    }
    return { mode: l.mode, toStop: l.toStop, line: { type: "LineString", coordinates: pts } };
  });

  // ---------- sizing ----------
  function resize() {
    W = window.innerWidth;
    H = window.innerHeight;
    globeCanvas.width = W * DPR;
    globeCanvas.height = H * DPR;
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    if (terra) terra.size(W, H, DPR);
    var isMobile = W < 720;
    R = Math.min(W, H) * (isMobile ? 0.36 : 0.34);
    CX = isMobile ? W / 2 : W * 0.42;
    CY = H * (isMobile ? 0.42 : 0.5);
    projection.translate([CX, CY]).scale(R * zoomBoost);
    drawStars();
    render();
  }

  function drawStars() {
    var sctx = starsCanvas.getContext("2d");
    starsCanvas.width = W * DPR;
    starsCanvas.height = H * DPR;
    sctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    sctx.clearRect(0, 0, W, H);
    var rnd = d3.randomLcg(42);
    var n = Math.floor((W * H) / 3200);
    for (var i = 0; i < n; i++) {
      var x = rnd() * W, y = rnd() * H;
      var r = rnd() * 1.1 + 0.2;
      var a = rnd() * 0.55 + 0.15;
      sctx.beginPath();
      sctx.arc(x, y, r, 0, 2 * Math.PI);
      sctx.fillStyle = "rgba(200,220,255," + a.toFixed(2) + ")";
      sctx.fill();
    }
  }

  // ---------- WebGL terrain globe (satellite imagery + hi-res city patches) ----------
  var terra = (function () {
    var gl = terraCanvas.getContext("webgl", { alpha: true, antialias: true }) ||
             terraCanvas.getContext("experimental-webgl", { alpha: true, antialias: true });
    if (!gl) return null;

    function sh(type, src) {
      var s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) {
        console.warn(gl.getShaderInfoLog(s));
        return null;
      }
      return s;
    }
    var vs = sh(gl.VERTEX_SHADER, [
      "attribute vec3 a_pos;",
      "attribute vec2 a_uv;",
      "uniform mat3 u_rot;",       // geographic cartesian -> view cartesian
      "uniform vec2 u_translate;", // globe center, CSS px (y down)
      "uniform float u_scale;",    // globe radius, CSS px
      "uniform vec2 u_view;",      // viewport, CSS px
      "varying vec2 v_uv;",
      "varying float v_depth;",
      "void main() {",
      "  vec3 p = u_rot * a_pos;",
      "  float sx = u_translate.x + p.y * u_scale;",
      "  float sy = u_translate.y - p.z * u_scale;",
      "  gl_Position = vec4(sx / u_view.x * 2.0 - 1.0, 1.0 - sy / u_view.y * 2.0, -p.x * 0.5, 1.0);",
      "  v_uv = a_uv;",
      "  v_depth = p.x;",
      "}",
    ].join("\n"));
    var fs = sh(gl.FRAGMENT_SHADER, [
      "#ifdef GL_FRAGMENT_PRECISION_HIGH",
      "precision highp float;",
      "#else",
      "precision mediump float;",
      "#endif",
      "uniform sampler2D u_tex;",
      "uniform float u_alpha;",
      "uniform float u_edge;",   // 1 on patches: soft-blend the borders
      "varying vec2 v_uv;",
      "varying float v_depth;",
      "void main() {",
      "  vec4 c = texture2D(u_tex, v_uv);",
      "  float shade = 0.52 + 0.48 * pow(max(v_depth, 0.0), 0.45);", // soft limb falloff
      "  float m = min(min(v_uv.x, 1.0 - v_uv.x), min(v_uv.y, 1.0 - v_uv.y));",
      "  float edge = mix(1.0, smoothstep(0.0, 0.09, m), u_edge);",
      "  gl_FragColor = vec4(c.rgb * shade, u_alpha * edge);",
      "}",
    ].join("\n"));
    if (!vs || !fs) return null;
    var prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) return null;
    gl.useProgram(prog);

    var DEG = Math.PI / 180;
    function cartLL(lon, lat, rad) {
      var l = lon * DEG, p = lat * DEG;
      return [rad * Math.cos(p) * Math.cos(l), rad * Math.cos(p) * Math.sin(l), rad * Math.sin(p)];
    }

    function buf(target, data) {
      var b = gl.createBuffer();
      gl.bindBuffer(target, b);
      gl.bufferData(target, data, gl.STATIC_DRAW);
      return b;
    }

    // base sphere mesh: seam column duplicated so texture uvs interpolate cleanly
    var LAT = 96, LON = 192;
    var verts = [], uvs = [], idx = [];
    for (var i = 0; i <= LAT; i++) {
      var lat = -90 + (180 * i) / LAT;
      for (var j = 0; j <= LON; j++) {
        var lon = -180 + (360 * j) / LON;
        var c = cartLL(lon, lat, 1);
        verts.push(c[0], c[1], c[2]);
        uvs.push(j / LON, (90 - lat) / 180);
      }
    }
    for (var r = 0; r < LAT; r++) {
      for (var q = 0; q < LON; q++) {
        var a = r * (LON + 1) + q, b = a + LON + 1;
        idx.push(a, b, a + 1, a + 1, b, b + 1);
      }
    }
    var sphere = {
      pos: buf(gl.ARRAY_BUFFER, new Float32Array(verts)),
      uv: buf(gl.ARRAY_BUFFER, new Float32Array(uvs)),
      el: buf(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(idx)),
      n: idx.length,
    };

    var aPos = gl.getAttribLocation(prog, "a_pos");
    var aUv = gl.getAttribLocation(prog, "a_uv");
    gl.enableVertexAttribArray(aPos);
    gl.enableVertexAttribArray(aUv);
    gl.enable(gl.DEPTH_TEST);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);

    function bindMesh(m) {
      gl.bindBuffer(gl.ARRAY_BUFFER, m.pos);
      gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, 0, 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, m.uv);
      gl.vertexAttribPointer(aUv, 2, gl.FLOAT, false, 0, 0);
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, m.el);
    }

    var U = {
      rot: gl.getUniformLocation(prog, "u_rot"),
      translate: gl.getUniformLocation(prog, "u_translate"),
      scale: gl.getUniformLocation(prog, "u_scale"),
      view: gl.getUniformLocation(prog, "u_view"),
      alpha: gl.getUniformLocation(prog, "u_alpha"),
      edge: gl.getUniformLocation(prog, "u_edge"),
    };

    function makeTexture(img, mipmap) {
      var tex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, img);
      if (mipmap) {
        gl.generateMipmap(gl.TEXTURE_2D);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
      } else {
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      }
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      var aniso = gl.getExtension("EXT_texture_filter_anisotropic");
      if (aniso) {
        gl.texParameterf(gl.TEXTURE_2D, aniso.TEXTURE_MAX_ANISOTROPY_EXT,
          Math.min(8, gl.getParameter(aniso.MAX_TEXTURE_MAX_ANISOTROPY_EXT)));
      }
      return tex;
    }

    var tex = null;
    var ready = false;
    var img = new Image();
    var maxTex = gl.getParameter(gl.MAX_TEXTURE_SIZE);
    img.onload = function () {
      tex = makeTexture(img, true);
      // whole-earth wrap wants REPEAT on S when POT
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.REPEAT);
      ready = true;
      render();
    };
    // 16k (13MB) only on big screens with a GPU that takes it; phones keep 8k.
    // A texture that fails to load steps down to the next size, so a copy of
    // this page that ships without the 16k file still draws the earth.
    // TOUR_TEXTURE_BASE lets a page keep its own data but borrow the textures.
    var texBase = window.TOUR_TEXTURE_BASE || "img/";
    var texChain = ["earth_16k.jpg", "earth_8k.jpg", "earth_4k.jpg"].slice(
      (maxTex >= 16384 && window.innerWidth >= 720) ? 0 : maxTex >= 8192 ? 1 : 2);
    img.onerror = function () {
      texChain.shift();
      if (texChain.length) img.src = texBase + texChain[0];
    };
    img.src = texBase + texChain[0];

    // ---- hi-res satellite patches, draped just above the sphere ----
    var SUB = 40;
    var patches = PATCH_DEFS.map(function (d) {
      var bb = d.bbox;
      return {
        file: d.file, bbox: bb, layer: d.layer || 0,
        fadeIn: d.layer ? 40 : 3,
        center: [(bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2],
        mesh: null, tex: null, loading: false, ready: false,
      };
    });
    patches.sort(function (a, b) { return a.layer - b.layer; });

    function patchMesh(p) {
      var bb = p.bbox, rad = p.layer ? 1.003 : 1.0015;
      var v = [], u = [], ix = [];
      for (var i = 0; i <= SUB; i++) {
        var lat = bb[1] + ((bb[3] - bb[1]) * i) / SUB;
        for (var j = 0; j <= SUB; j++) {
          var lon = bb[0] + ((bb[2] - bb[0]) * j) / SUB;
          var c = cartLL(lon, lat, rad);
          v.push(c[0], c[1], c[2]);
          u.push(j / SUB, 1 - i / SUB); // image row 0 = north
        }
      }
      for (var r = 0; r < SUB; r++) {
        for (var q = 0; q < SUB; q++) {
          var a = r * (SUB + 1) + q, b = a + SUB + 1;
          ix.push(a, b, a + 1, a + 1, b, b + 1);
        }
      }
      return {
        pos: buf(gl.ARRAY_BUFFER, new Float32Array(v)),
        uv: buf(gl.ARRAY_BUFFER, new Float32Array(u)),
        el: buf(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(ix)),
        n: ix.length,
      };
    }

    function loadPatch(p) {
      if (p.loading || p.ready) return;
      p.loading = true;
      var im = new Image();
      im.onload = function () {
        p.tex = makeTexture(im, true); // 2048x2048 POT -> mipmaps ok
        if (!p.mesh) p.mesh = patchMesh(p);
        p.ready = true;
        p.loading = false;
        render();
      };
      im.onerror = function () { p.loading = false; p.failed = true; };
      if (!p.failed) im.src = p.file;
    }

    function unloadFar(center) {
      var loaded = patches.filter(function (p) { return p.ready; });
      if (loaded.length <= 9) return;
      loaded.sort(function (a, b) {
        return d3.geoDistance(b.center, center) - d3.geoDistance(a.center, center);
      });
      var far = loaded[0];
      if (d3.geoDistance(far.center, center) > 1.4) {
        gl.deleteTexture(far.tex);
        far.tex = null;
        far.ready = false;
      }
    }

    function patchAlpha(p, z) {
      return Math.max(0, Math.min(1, (z - p.fadeIn) / p.fadeIn));
    }

    return {
      isReady: function () { return ready; },
      size: function (w, h, dpr) {
        terraCanvas.width = w * dpr;
        terraCanvas.height = h * dpr;
        gl.viewport(0, 0, terraCanvas.width, terraCanvas.height);
      },
      // start fetching any patch the current view is heading into
      ensure: function (center, z) {
        for (var i = 0; i < patches.length; i++) {
          var p = patches[i];
          if (p.ready || p.loading || p.failed) continue;
          if (z >= p.fadeIn * 0.5 && d3.geoDistance(p.center, center) < 1.25) loadPatch(p);
        }
        unloadFar(center);
      },
      preloadAt: function (coords) {
        for (var i = 0; i < patches.length; i++) {
          if (d3.geoDistance(patches[i].center, coords) < 0.12) loadPatch(patches[i]);
        }
      },
      draw: function () {
        if (!ready) return;
        var r = projection.rotate();
        // exact same rotation d3 uses — derive the matrix from d3 itself
        var rot = d3.geoRotation([r[0], r[1]]);
        function cart(g) {
          var l = g[0] * DEG, p = g[1] * DEG;
          return [Math.cos(p) * Math.cos(l), Math.cos(p) * Math.sin(l), Math.sin(p)];
        }
        var c1 = cart(rot([0, 0])), c2 = cart(rot([90, 0])), c3 = cart(rot([0, 90]));
        gl.uniformMatrix3fv(U.rot, false, [
          c1[0], c1[1], c1[2],
          c2[0], c2[1], c2[2],
          c3[0], c3[1], c3[2],
        ]);
        gl.uniform2f(U.translate, CX, CY);
        gl.uniform1f(U.scale, projection.scale());
        gl.uniform2f(U.view, W, H);
        gl.clearColor(0, 0, 0, 0);
        gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

        gl.uniform1f(U.alpha, 1);
        gl.uniform1f(U.edge, 0);
        gl.bindTexture(gl.TEXTURE_2D, tex);
        bindMesh(sphere);
        gl.drawElements(gl.TRIANGLES, sphere.n, gl.UNSIGNED_SHORT, 0);

        var viewCtr = [-r[0], -r[1]];
        gl.uniform1f(U.edge, 1);
        for (var i = 0; i < patches.length; i++) {
          var p = patches[i];
          if (!p.ready) continue;
          var a = patchAlpha(p, zoomBoost);
          if (a <= 0) continue;
          if (d3.geoDistance(p.center, viewCtr) > 1.5) continue;
          gl.uniform1f(U.alpha, a);
          gl.bindTexture(gl.TEXTURE_2D, p.tex);
          bindMesh(p.mesh);
          gl.drawElements(gl.TRIANGLES, p.mesh.n, gl.UNSIGNED_SHORT, 0);
        }
      },
    };
  })();

  // ---------- render ----------
  var pulse = 0;

  function visible(coords) {
    var r = projection.rotate();
    return d3.geoDistance(coords, [-r[0], -r[1]]) < Math.PI / 2 - 0.05;
  }

  function render() {
    ctx.clearRect(0, 0, W, H);
    var scale = projection.scale();
    var hasTerra = terra && terra.isReady();

    // atmosphere glow
    var glow = ctx.createRadialGradient(CX, CY, scale * 0.85, CX, CY, scale * 1.35);
    glow.addColorStop(0, "rgba(70,130,255,0.16)");
    glow.addColorStop(1, "rgba(70,130,255,0)");
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(CX, CY, scale * 1.35, 0, 2 * Math.PI);
    ctx.fill();

    if (hasTerra) {
      terra.draw(); // real satellite terrain on the WebGL layer below
    } else {
      // vector fallback (no WebGL / texture still loading)
      var ocean = ctx.createRadialGradient(
        CX - scale * 0.35, CY - scale * 0.4, scale * 0.1, CX, CY, scale * 1.05);
      ocean.addColorStop(0, "#12305e");
      ocean.addColorStop(0.55, "#0b1f42");
      ocean.addColorStop(1, "#060f26");
      ctx.beginPath();
      geoPath(SPHERE);
      ctx.fillStyle = ocean;
      ctx.fill();
      ctx.beginPath();
      geoPath(graticule);
      ctx.strokeStyle = "rgba(120,160,230,0.10)";
      ctx.lineWidth = 0.6;
      ctx.stroke();
      if (land) {
        ctx.beginPath();
        geoPath(land);
        ctx.fillStyle = "#1c3f66";
        ctx.fill();
        ctx.strokeStyle = "rgba(140,200,255,0.35)";
        ctx.lineWidth = 0.7;
        ctx.stroke();
      }
    }

    // limb
    ctx.beginPath();
    geoPath(SPHERE);
    ctx.strokeStyle = "rgba(140,190,255,0.5)";
    ctx.lineWidth = 1.2;
    ctx.stroke();

    drawRoute();
    drawCities();
    drawMarkers();
  }

  // ---------- itinerary city labels + tap targets (appear as you zoom in) ----------
  var cityHits = [];

  function drawCities() {
    cityHits = [];
    if (zoomBoost < 4) return;
    var a = Math.min(1, (zoomBoost - 4) / 1.2); // fade in between 4x and ~5.2x
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = "600 11px -apple-system, 'Segoe UI', sans-serif";
    for (var i = 0; i < STOPS.length; i++) {
      var cs = STOPS[i].cities;
      if (!cs) continue;
      var sp = visible(STOPS[i].coords) ? projection(STOPS[i].coords) : null;
      for (var j = 0; j < cs.length; j++) {
        if (!visible(cs[j].coords)) continue;
        var p = projection(cs[j].coords);
        var d = sp ? Math.hypot(p[0] - sp[0], p[1] - sp[1]) : 1e9;
        cityHits.push({ x: p[0], y: p[1], si: i, ci: j });
        if (d > 8) { // its own dot, unless it sits under the stop badge
          ctx.beginPath();
          ctx.arc(p[0], p[1], 3.2, 0, 2 * Math.PI);
          ctx.fillStyle = "rgba(255,214,140," + (0.95 * a).toFixed(2) + ")";
          ctx.fill();
          ctx.strokeStyle = "rgba(8,13,28," + (0.9 * a).toFixed(2) + ")";
          ctx.lineWidth = 1.4;
          ctx.stroke();
        }
        // label below (skipped mid-range where it would crowd the badge,
        // and when it would just repeat the stop's own label)
        if ((d <= 8 || d > 26) && cs[j].name !== STOPS[i].name) {
          var ly = d <= 8 ? p[1] + 30 : p[1] + 16;
          mapText(cs[j].name, p[0], ly + 0.5, "rgba(255,232,190," + a.toFixed(2) + ")", a);
        }
      }
    }
    ctx.restore();
  }

  function drawRoute() {
    // every sample leg is always on the map
    for (var i = 0; i < LEGS.length; i++) {
      var leg = LEGS[i];
      var hot = leg.toStop === active && !flying; // the legs that bring us here
      ctx.beginPath();
      geoPath(leg.line);
      ctx.strokeStyle = "rgba(4,8,20,0.55)"; // dark halo so the route reads on bright terrain
      ctx.lineWidth = hot ? 4.4 : 3.4;
      ctx.setLineDash([]);
      ctx.stroke();
      if (leg.mode === "fly") {
        ctx.strokeStyle = hot ? "rgba(235,248,255,0.98)" : "rgba(127,212,255,0.85)";
        ctx.lineWidth = hot ? 2.2 : 1.6;
        ctx.setLineDash([5, 4]);
        ctx.lineDashOffset = -pulse * 18;
      } else { // ferry + sail hug the water: solid teal
        ctx.strokeStyle = hot ? "rgba(235,255,248,0.98)" : "rgba(110,225,200,0.9)";
        ctx.lineWidth = hot ? 2.4 : 1.8;
        ctx.setLineDash(leg.mode === "sail" ? [2, 5] : []);
        ctx.lineCap = "round";
      }
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.lineCap = "butt";
    }
    // vehicle head while a flight animation is running
    if (flightHead && visible(flightHead)) {
      var hp = projection(flightHead);
      ctx.beginPath();
      ctx.arc(hp[0], hp[1], 13, 0, 2 * Math.PI);
      ctx.fillStyle = "rgba(8,13,28,0.9)";
      ctx.fill();
      ctx.strokeStyle = "rgba(220,240,255,0.9)";
      ctx.lineWidth = 1.5;
      ctx.stroke();
      if (flightMode === "sail" || flightMode === "ferry") {
        drawIcon(ICON_BOAT, hp[0], hp[1], 16, 0, "#f2f8ff");
      } else {
        drawIcon(ICON_PLANE, hp[0], hp[1], 18, flightAngle + Math.PI / 2, "#f2f8ff");
      }
    }
  }

  function drawMarkers() {
    for (var i = 0; i < STOPS.length; i++) {
      var c = STOPS[i].coords;
      if (!visible(c)) continue;
      var p = projection(c);
      var isActive = i === active && !flying;

      // badge disc so the vehicle icon reads crisply on any background — no glow
      var disc = isActive ? 16 : 11;
      ctx.beginPath();
      ctx.arc(p[0], p[1], disc, 0, 2 * Math.PI);
      ctx.fillStyle = "rgba(8,13,28,0.9)";
      ctx.fill();
      ctx.strokeStyle = isActive ? "#7fd4ff" : "rgba(127,212,255,0.6)";
      ctx.lineWidth = isActive ? 2 : 1.3;
      ctx.stroke();

      // the marker itself: boat or plane by how we travel there
      var iconPath = STOPS[i].mode === "sail" ? ICON_BOAT : ICON_PLANE;
      drawIcon(iconPath, p[0], p[1], isActive ? 21 : 14, 0, isActive ? "#ffffff" : "#dcecff");

      // label for active stop — clean map-style text, no bubble
      if (isActive) {
        ctx.font = "700 13px -apple-system, 'Segoe UI', sans-serif";
        mapText(STOPS[i].name, p[0] + 14, p[1] - 14, "#ffffff", 1);
      } else if (zoomBoost >= 2.5 && i !== STOPS.length - 1) {
        // when zoomed in, every visible stop gets a (smaller) name label too
        ctx.font = "600 11px -apple-system, 'Segoe UI', sans-serif";
        mapText(STOPS[i].name, p[0] + 12, p[1] - 12, "rgba(232,242,255,0.95)", 1);
      }
    }
  }

  // map-style label: white-ish text with a dark outline, like real satellite maps
  function mapText(txt, x, y, fill, alpha) {
    ctx.save();
    ctx.lineJoin = "round";
    ctx.strokeStyle = "rgba(6,10,22," + (0.85 * (alpha == null ? 1 : alpha)).toFixed(2) + ")";
    ctx.lineWidth = 3.5;
    ctx.strokeText(txt, x, y);
    ctx.fillStyle = fill;
    ctx.fillText(txt, x, y);
    ctx.restore();
  }

  function roundRect(x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  // ---------- ambient animation loop ----------
  var lastElapsed = 0;
  var lastEnsure = 0;
  d3.timer(function (elapsed) {
    pulse = (elapsed / 1600) % 1;
    var dt = elapsed - lastElapsed;
    lastElapsed = elapsed;
    if (idleSpin && !flying && dt > 0 && dt < 200) {
      var r = projection.rotate();
      projection.rotate([r[0] + dt * 0.003, r[1]]); // lazy 3°/s ambient spin
    }
    if (terra && elapsed - lastEnsure > 500) {
      lastEnsure = elapsed;
      var rr = projection.rotate();
      terra.ensure([-rr[0], -rr[1]], zoomBoost);
    }
    if (!flying) render();
  });

  function stopIdle() { idleSpin = false; }

  // ---------- flight between stops / into towns ----------
  function flyBase(toCoords, toZoom, mode, done) {
    clearTimeout(advanceTimer);
    clearTimeout(cardTimer);
    stopIdle();
    dismissHint();
    hideCard();
    flying = true;
    flightMode = mode;
    if (terra) terra.preloadAt(toCoords);

    var r0 = projection.rotate();
    var from = [-r0[0], -r0[1]];
    var ip = d3.geoInterpolate(from, toCoords);
    var dist = d3.geoDistance(from, toCoords);
    var dur = Math.max(1600, Math.min(6500, dist * 2600));
    var z0 = Math.max(0.1, zoomBoost), z1 = toZoom || 2.2;
    var lz0 = Math.log(z0), lz1 = Math.log(z1);
    // pull back mid-flight far enough that both ends fit in view;
    // long hops go to (near) whole-globe, town hops just lift a little
    var midZ = Math.max(0.9, Math.min(Math.max(z0, z1), 2.2 / Math.max(dist, 0.004)));

    var lastP = null;
    var t0 = performance.now();
    function frame(now) {
      var p = Math.min(1, (now - t0) / dur);
      var e = d3.easeCubicInOut(p);
      var look = ip(e);
      projection.rotate([-look[0], -look[1]]);
      var zArc = Math.sin(Math.PI * e); // 0→1→0
      var zb = Math.exp(lz0 + (lz1 - lz0) * e);
      var zm = Math.min(zb, midZ);
      zoomBoost = zb * Math.pow(zm / zb, zArc);
      projection.scale(R * zoomBoost);
      flightHead = look;
      var hp = projection(look);
      if (lastP && (hp[0] !== lastP[0] || hp[1] !== lastP[1])) {
        flightAngle = Math.atan2(hp[1] - lastP[1], hp[0] - lastP[0]);
      }
      lastP = hp;
      render();
      if (p < 1) {
        requestAnimationFrame(frame);
      } else {
        flightHead = null;
        flying = false;
        zoomBoost = z1;
        projection.scale(R * zoomBoost);
        done();
      }
    }
    requestAnimationFrame(frame);
  }

  function flyTo(idx, opts) {
    opts = opts || {};
    if (flying) return;
    if (idx === active && activeCity === null && !opts.force) { showCard(); return; }
    var mode = (STOPS[idx].arriveBy || STOPS[idx].mode) === "sail" ? "sail" : "fly";
    flyBase(STOPS[idx].coords, STOPS[idx].zoom || 2.2, mode, function () {
      active = idx;
      activeCity = null;
      syncChips();
      render();
      lingerThenCard();
    });
  }

  function flyToCity(si, ci) {
    if (flying) return;
    var c = STOPS[si].cities[ci];
    if (!c.info) { flyTo(si, { force: true }); return; } // single-town stop: its card IS the stop card
    flyBase(c.coords, c.zoom || 300, "fly", function () {
      active = si;
      activeCity = ci;
      syncChips();
      render();
      lingerThenCard();
    });
  }

  // land, hold on the view a beat, then slide the card in
  function lingerThenCard() {
    clearTimeout(cardTimer);
    cardTimer = setTimeout(showCard, LINGER_MS);
  }

  // ---------- card ----------
  function showCard() {
    var s = STOPS[active];
    var city = (activeCity !== null && s.cities) ? s.cities[activeCity] : null;
    var src = city || s;

    card.querySelector(".step").textContent = city
      ? s.flag + " " + s.name + " · town by town"
      : "Stop " + (active + 1) + " of " + STOPS.length;
    card.querySelector("h2").innerHTML =
      '<span class="flag"></span><span class="nm"></span>';
    card.querySelector(".flag").textContent = city ? "📍" : s.flag;
    card.querySelector(".nm").textContent = city ? city.name : s.name;

    var placeEl = card.querySelector(".place");
    placeEl.innerHTML = "";
    if (!city && s.stayUrl) {
      var a = document.createElement("a");
      a.href = s.stayUrl;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = s.place + " ↗";
      placeEl.appendChild(a);
    } else {
      placeEl.textContent = city ? (city.tag || "") : s.place;
    }
    card.querySelector(".dates").textContent = src.dates || s.dates;
    var qk = card.querySelector(".quick");
    qk.textContent = src.quick || "";
    qk.style.display = src.quick ? "" : "none";

    // one-tap dive into Google Maps, pinned on this exact spot
    var gm = card.querySelector(".gmaps");
    var gc = src.coords || s.coords;
    gm.href = "https://www.google.com/maps/search/?api=1&query=" +
      gc[1].toFixed(5) + "," + gc[0].toFixed(5);
    tickClocks(); // refresh the card clock for the new stop immediately

    // town hopper — every town of a multi-town stop, one tap away from any card
    var tw = card.querySelector(".towns");
    tw.innerHTML = "";
    var townList = (s.cities || []).filter(function (c) { return c.info && !c.layover; });
    if (townList.length > 1 || (townList.length === 1 && city)) {
      if (city) {
        var back = document.createElement("button");
        back.className = "town up";
        back.textContent = "◂ " + s.name;
        back.addEventListener("click", function () { flyTo(active, { force: true }); });
        tw.appendChild(back);
      }
      townList.forEach(function (c) {
        var b = document.createElement("button");
        b.className = "town" + (city === c ? " on" : "");
        b.textContent = c.name.split(" ·")[0];
        var ci = s.cities.indexOf(c);
        b.addEventListener("click", function () {
          if (city !== c) flyToCity(active, ci);
        });
        tw.appendChild(b);
      });
    }
    tw.style.display = tw.children.length ? "" : "none";

    card.querySelector(".blurb").textContent = src.blurb || "";

    // Getting there — the legs (flights & ferries) that lead to this stop
    var tvh = card.querySelector(".travel-h");
    var tv = card.querySelector(".travel");
    tv.innerHTML = "";
    if (!city) {
      RAWLEGS.forEach(function (l) {
        if (l.toStop !== active) return;
        var li = document.createElement("li");
        var lg = document.createElement("span");
        lg.className = "lg";
        lg.textContent = (MODE_GLYPH[l.mode] || "✈") + "  " + l.label;
        var nt = document.createElement("span");
        nt.className = "nt";
        nt.textContent = l.note || "";
        li.appendChild(lg);
        li.appendChild(nt);
        tv.appendChild(li);
      });
    }
    var showTravel = tv.children.length > 0;
    tvh.style.display = showTravel ? "" : "none";
    tv.style.display = showTravel ? "" : "none";

    var hl = card.querySelector(".highlights");
    hl.innerHTML = "";
    var hlItems = city ? (city.info || []) : (s.highlights || []);
    hlItems.forEach(function (h) {
      var li = document.createElement("li");
      li.textContent = h;
      hl.appendChild(li);
    });
    hl.style.display = hlItems.length ? "" : "none";

    // Say it like a local — a phrasebook line-up for this stop's language.
    // Towns inherit nothing (a town may carry its own set); src covers both.
    var phh = card.querySelector(".phrases-h");
    var phl = card.querySelector(".phrases");
    phl.innerHTML = "";
    (src.phrases || []).forEach(function (w) {
      var li = document.createElement("li");
      var loc = document.createElement("span");
      loc.className = "loc";
      loc.textContent = w.p;
      li.appendChild(loc);
      if (w.say) {
        var say = document.createElement("span");
        say.className = "say";
        say.textContent = w.say;
        li.appendChild(say);
      }
      var mn = document.createElement("span");
      mn.className = "mn";
      mn.textContent = w.m;
      li.appendChild(mn);
      phl.appendChild(li);
    });
    var showPhr = phl.children.length > 0;
    phh.style.display = showPhr ? "" : "none";
    phl.style.display = showPhr ? "" : "none";

    var facts = card.querySelector(".facts");
    facts.innerHTML = "";
    (city ? [] : (s.facts || [])).forEach(function (f) {
      var li = document.createElement("li");
      li.textContent = f;
      facts.appendChild(li);
    });
    facts.style.display = (!city && s.facts && s.facts.length) ? "" : "none";

    var ph = card.querySelector(".photos");
    ph.innerHTML = "";
    (city ? city.photos || [] : s.photos || []).forEach(function (srcUrl) {
      var im = document.createElement("img");
      im.alt = "";
      im.src = srcUrl;
      im.addEventListener("click", function () { openLightbox(srcUrl); });
      ph.appendChild(im);
    });
    ph.style.display = ph.children.length ? "" : "none";
    ph.scrollLeft = 0;

    // the tour's own photos — button opens the slideshow
    curOurs = src.ours || [];
    var ob = card.querySelector(".ours");
    ob.hidden = curOurs.length === 0;
    if (curOurs.length) {
      ob.textContent = "📸 Our photos · " + curOurs.length;
    }

    card.classList.add("visible");
    if (playing) {
      clearTimeout(advanceTimer);
      advanceTimer = setTimeout(next, city ? CITY_MS : CARD_MS);
    }
  }

  function hideCard() { card.classList.remove("visible"); }

  card.querySelector(".close").addEventListener("click", function () {
    clearTimeout(advanceTimer);
    if (playing) { playing = false; btnPlay.textContent = "▶"; }
    hideCard();
  });

  // ---------- photo lightbox ----------
  var lightbox = document.getElementById("lightbox");
  var lbImg = lightbox.querySelector("img");

  function openLightbox(src) {
    lbImg.src = src;
    lightbox.hidden = false;
    clearTimeout(advanceTimer); // hold the tour while the photo is open
  }

  function closeLightbox() {
    if (lightbox.hidden) return;
    lightbox.hidden = true;
    lbImg.src = "";
    if (playing && !flying) advanceTimer = setTimeout(next, CARD_MS);
  }

  lightbox.addEventListener("click", closeLightbox);

  // ---------- our-photos slideshow ----------
  var slides = document.getElementById("slides");
  var slImg = slides.querySelector(".s-stage img");
  var slCap = slides.querySelector(".s-cap");
  var slCount = slides.querySelector(".s-count");
  var curOurs = [];      // the open card's own-photo list (set by showCard)
  var slList = [], slIdx = 0, slTimer = null;
  var SLIDE_MS = 4500;

  function slSrc(it) { return typeof it === "string" ? it : it.src; }

  function showSlide(i) {
    slIdx = (i + slList.length) % slList.length;
    var it = slList[slIdx];
    slImg.src = slSrc(it);
    slCap.textContent = typeof it === "string" ? "" : it.cap || "";
    slCount.textContent = (slIdx + 1) + " / " + slList.length;
    var nx = new Image(); // keep the next one warm
    nx.src = slSrc(slList[(slIdx + 1) % slList.length]);
  }

  function armSlides() {
    clearTimeout(slTimer);
    if (slList.length > 1)
      slTimer = setTimeout(function () { showSlide(slIdx + 1); armSlides(); }, SLIDE_MS);
  }

  function openSlides(list) {
    if (!list || !list.length) return;
    slList = list;
    slides.hidden = false;
    showSlide(0);
    armSlides();
    clearTimeout(advanceTimer); // hold the tour while we're reminiscing
  }

  function closeSlides() {
    if (slides.hidden) return;
    slides.hidden = true;
    clearTimeout(slTimer);
    slImg.src = "";
    if (playing && !flying) advanceTimer = setTimeout(next, CARD_MS);
  }

  // first manual step hands control to the viewer: the 4.5s auto-advance
  // stops for good (it stacked on top of taps and read as a double-step)
  function manualSlide(i) { clearTimeout(slTimer); showSlide(i); }

  card.querySelector(".ours").addEventListener("click", function () { openSlides(curOurs); });
  slides.querySelector(".s-close").addEventListener("click", closeSlides);
  slides.querySelector(".s-prev").addEventListener("click", function () { manualSlide(slIdx - 1); });
  slides.querySelector(".s-next").addEventListener("click", function () { manualSlide(slIdx + 1); });

  // swipe through on touch
  var slTouchX = null;
  slides.addEventListener("touchstart", function (ev) {
    if (ev.touches.length === 1) slTouchX = ev.touches[0].clientX;
  }, { passive: true });
  slides.addEventListener("touchend", function (ev) {
    if (slTouchX == null) return;
    var dx = ev.changedTouches[0].clientX - slTouchX;
    slTouchX = null;
    if (Math.abs(dx) > 40) { manualSlide(slIdx + (dx < 0 ? 1 : -1)); }
  });

  window.addEventListener("keydown", function (ev) {
    if (!slides.hidden) {
      if (ev.key === "Escape") closeSlides();
      else if (ev.key === "ArrowRight") { manualSlide(slIdx + 1); }
      else if (ev.key === "ArrowLeft") { manualSlide(slIdx - 1); }
      return;
    }
    if (ev.key === "Escape") closeLightbox();
  });

  // the walk: every stop, then each of its towns, in travel order
  var SEQ = (function () {
    var seq = [];
    STOPS.forEach(function (s, i) {
      seq.push({ si: i, ci: null });
      (s.cities || []).forEach(function (c, j) {
        // layovers keep their card but stay OUT of the walk —
        // the tour must never fly backwards off the route. A town named the
        // same as its stop is the same card twice — skip it too.
        if (c.info && !c.layover && c.name !== s.name) seq.push({ si: i, ci: j });
      });
    });
    return seq;
  })();

  function seqIndex() {
    for (var k = 0; k < SEQ.length; k++)
      if (SEQ[k].si === active && SEQ[k].ci === activeCity) return k;
    return 0;
  }

  function stepSeq(dir) {
    var t = SEQ[(seqIndex() + dir + SEQ.length) % SEQ.length];
    if (t.ci === null) flyTo(t.si, { force: true });
    else flyToCity(t.si, t.ci);
  }

  function next() { stepSeq(1); }
  function prev() { stepSeq(-1); }

  // ---------- timeline chips ----------
  STOPS.forEach(function (s, i) {
    var chip = document.createElement("button");
    chip.className = "chip";
    chip.innerHTML = '<span class="n"></span><span class="t"></span><span class="clk"></span>';
    chip.querySelector(".n").textContent = i + 1;
    chip.querySelector(".t").textContent = s.flag + " " + s.name;
    chip.addEventListener("click", function () { flyTo(i, { force: true }); });
    timeline.appendChild(chip);
  });

  // ---------- live local-time clocks ----------
  var timeFmts = {}, dayFmts = {};
  function fmtFor(cache, tz, opts) {
    if (!(tz in cache)) {
      try { cache[tz] = new Intl.DateTimeFormat("en-US", Object.assign({ timeZone: tz }, opts)); }
      catch (e) { cache[tz] = null; }
    }
    return cache[tz];
  }
  function localTime(tz) {
    var f = fmtFor(timeFmts, tz, { hour: "numeric", minute: "2-digit" });
    return f ? f.format(new Date()) : "";
  }
  function localDay(tz) {
    var f = fmtFor(dayFmts, tz, { weekday: "long" });
    return f ? f.format(new Date()) : "";
  }
  var clkEls = timeline.querySelectorAll(".chip .clk");
  var cardClock = card.querySelector(".clock");
  function tickClocks() {
    STOPS.forEach(function (s, i) {
      if (s.tz) clkEls[i].textContent = localTime(s.tz);
    });
    var a = STOPS[active];
    cardClock.textContent = a.tz
      ? "🕒 " + localTime(a.tz) + " " + localDay(a.tz) + " there now"
      : "";
  }
  setInterval(tickClocks, 15000);
  tickClocks();

  function syncChips() {
    var chips = timeline.querySelectorAll(".chip");
    chips.forEach(function (c, i) {
      c.classList.toggle("active", i === active);
      if (i === active) c.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
    });
  }

  // ---------- controls ----------
  btnPlay.addEventListener("click", function () {
    playing = !playing;
    btnPlay.textContent = playing ? "⏸" : "▶";
    stopIdle();
    if (playing) {
      if (card.classList.contains("visible")) advanceTimer = setTimeout(next, 1200);
      else flyTo(active, { force: true }); // kick the tour off from here
    } else clearTimeout(advanceTimer);
  });
  btnNext.addEventListener("click", function () { clearTimeout(advanceTimer); next(); });
  btnPrev.addEventListener("click", function () { clearTimeout(advanceTimer); prev(); });

  // ---------- manual explore: drag to spin, wheel/pinch to zoom ----------
  var MINZ = 0.7, MAXZ = 700;
  var pointers = {};          // pointerId -> [x, y]
  var downXY = null;          // where the primary pointer went down
  var dragMoved = false;      // suppresses the marker-click after a drag
  var lastPinchDist = 0;
  var hint = document.getElementById("hint");

  function pauseTour() {
    clearTimeout(advanceTimer);
    clearTimeout(cardTimer);
    stopIdle();
    if (playing) { playing = false; btnPlay.textContent = "▶"; }
  }

  function dismissHint() {
    if (hint && !hint.classList.contains("gone")) hint.classList.add("gone");
  }

  // ---------- dive mode: past the globe's max zoom, hand off to a real ----------
  // tile map (Leaflet + same-origin Esri imagery proxy) that renders fully
  // down to street level anywhere on Earth. Zoom back out and you land on
  // the globe in the same spot.
  var DIVE_Z = 620;            // zoomBoost where the globe runs out of pixels
  var DIVE_EXIT_MAPZ = 10;     // zooming the map out this far returns to the globe
  var dive = { on: false, map: null };
  var diveEl = document.getElementById("dive");

  function enterDive(coords) {
    if (dive.on || !window.L || !coords) return;
    dive.on = true;
    pauseTour();
    dismissHint();
    hideCard();
    diveEl.classList.add("on");
    // continuity: enter the map at the same metres-per-pixel the globe shows
    var z = Math.round(Math.max(DIVE_EXIT_MAPZ + 1.5,
      Math.min(19, Math.log2(2 * Math.PI * projection.scale() / 256))));
    if (!dive.map) {
      dive.map = L.map("divemap", { zoomControl: true, worldCopyJump: true });
      // TOUR_TILE_URL: a copy of this page served from another origin (an
      // app) points the street-level map back at this instance's tile proxy.
      L.tileLayer(window.TOUR_TILE_URL || "/api/site/tour-tile/{z}/{x}/{y}", {
        maxZoom: 19,
        attribution: "Imagery &copy; Esri &mdash; Maxar, Earthstar Geographics",
      }).addTo(dive.map);
      dive.map.on("zoomend", function () {
        if (dive.on && dive.map.getZoom() <= DIVE_EXIT_MAPZ) exitDive();
      });
    }
    dive.map.setView([coords[1], coords[0]], z, { animate: false });
    setTimeout(function () { if (dive.map) dive.map.invalidateSize(); }, 80);
  }

  function exitDive() {
    if (!dive.on) return;
    dive.on = false;
    var c = dive.map.getCenter();
    var scale = (256 * Math.pow(2, dive.map.getZoom())) / (2 * Math.PI);
    zoomBoost = Math.max(MINZ, Math.min(MAXZ * 0.6, scale / R));
    projection.rotate([-c.lng, -c.lat]);
    projection.scale(R * zoomBoost);
    if (terra) terra.ensure([c.lng, c.lat], zoomBoost);
    diveEl.classList.remove("on");
    render();
  }

  document.getElementById("diveback").addEventListener("click", exitDive);
  window.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") exitDive();
  });

  // map-style zoom: the point under the cursor / pinch center stays put,
  // so you can dive straight into any spot on the globe
  function applyZoom(factor, ax, ay) {
    var anchor = null;
    if (ax != null) {
      var g = projection.invert([ax, ay]);
      if (g && isFinite(g[0]) && isFinite(g[1]) && visible(g)) anchor = g;
    }
    zoomBoost = Math.max(MINZ, Math.min(MAXZ, zoomBoost * factor));
    projection.scale(R * zoomBoost);
    if (anchor) {
      var p = projection(anchor);
      var k = 90 / (R * zoomBoost); // same degrees-per-pixel feel as dragging
      var r = projection.rotate();
      projection.rotate([
        r[0] - (p[0] - ax) * k,
        Math.max(-89, Math.min(89, r[1] + (p[1] - ay) * k)),
      ]);
    }
    if (!flying && factor > 1 && zoomBoost >= DIVE_Z) {
      var rr2 = projection.rotate();
      enterDive(anchor || [-rr2[0], -rr2[1]]);
      return;
    }
    render();
  }

  // double-tap / double-click: a smooth dive into that exact spot
  function diveTo(ax, ay, factor) {
    pauseTour();
    dismissHint();
    hideCard();
    var steps = 22, i = 0;
    var per = Math.pow(factor, 1 / steps);
    (function tick() {
      if (flying || dive.on) return;
      applyZoom(per, ax, ay);
      if (++i < steps) requestAnimationFrame(tick);
    })();
  }

  globeCanvas.addEventListener("pointerdown", function (ev) {
    if (flying) return;
    globeCanvas.setPointerCapture(ev.pointerId);
    pointers[ev.pointerId] = [ev.clientX, ev.clientY];
    var ids = Object.keys(pointers);
    if (ids.length === 1) { downXY = [ev.clientX, ev.clientY]; dragMoved = false; }
    if (ids.length === 2) {
      var a = pointers[ids[0]], b = pointers[ids[1]];
      lastPinchDist = Math.hypot(a[0] - b[0], a[1] - b[1]);
    }
  });

  globeCanvas.addEventListener("pointermove", function (ev) {
    if (!(ev.pointerId in pointers) || flying) return;
    var prev = pointers[ev.pointerId];
    pointers[ev.pointerId] = [ev.clientX, ev.clientY];
    var ids = Object.keys(pointers);

    if (ids.length >= 2) {           // pinch zoom
      var a = pointers[ids[0]], b = pointers[ids[1]];
      var d = Math.hypot(a[0] - b[0], a[1] - b[1]);
      if (lastPinchDist > 0 && d > 0) {
        dragMoved = true;
        pauseTour(); dismissHint();
        var rect0 = globeCanvas.getBoundingClientRect();
        applyZoom(d / lastPinchDist,
          (a[0] + b[0]) / 2 - rect0.left, (a[1] + b[1]) / 2 - rect0.top);
      }
      lastPinchDist = d;
      return;
    }

    var dx = ev.clientX - prev[0], dy = ev.clientY - prev[1];
    if (!dragMoved && downXY) {
      var tot = Math.abs(ev.clientX - downXY[0]) + Math.abs(ev.clientY - downXY[1]);
      if (tot < 5) return;           // still a tap, not a drag
      dragMoved = true;
      globeCanvas.classList.add("dragging");
      pauseTour(); dismissHint();
    }
    if (!dragMoved) return;
    var k = 90 / (R * zoomBoost);    // degrees per pixel, gentler when zoomed in
    var r = projection.rotate();
    projection.rotate([
      r[0] + dx * k,
      Math.max(-89, Math.min(89, r[1] - dy * k)),
    ]);
    render();
  });

  function endPointer(ev) {
    delete pointers[ev.pointerId];
    if (Object.keys(pointers).length < 2) lastPinchDist = 0;
    if (Object.keys(pointers).length === 0) {
      globeCanvas.classList.remove("dragging");
      downXY = null;
    }
  }
  globeCanvas.addEventListener("pointerup", endPointer);
  globeCanvas.addEventListener("pointercancel", endPointer);

  globeCanvas.addEventListener("wheel", function (ev) {
    if (flying) return;
    ev.preventDefault();
    pauseTour(); dismissHint();
    var rect = globeCanvas.getBoundingClientRect();
    applyZoom(Math.exp(-ev.deltaY * 0.0016),
      ev.clientX - rect.left, ev.clientY - rect.top);
  }, { passive: false });

  // double-tap / double-click anywhere = zoom straight into that location
  globeCanvas.addEventListener("dblclick", function (ev) {
    if (flying) return;
    ev.preventDefault();
    var rect = globeCanvas.getBoundingClientRect();
    diveTo(ev.clientX - rect.left, ev.clientY - rect.top, 2.6);
  });

  // tap a town for its card, or a stop marker to jump there
  globeCanvas.addEventListener("click", function (ev) {
    if (dragMoved) { dragMoved = false; return; } // that was a drag, not a click
    if (flying) return;
    var rect = globeCanvas.getBoundingClientRect();
    var mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    // towns first (they carry their own cards and sit above the terrain)
    for (var h = 0; h < cityHits.length; h++) {
      var t = cityHits[h];
      if (!STOPS[t.si].cities[t.ci].info) continue;
      var ddx = t.x - mx, ddy = t.y - my;
      if (ddx * ddx + ddy * ddy < 500) { flyToCity(t.si, t.ci); return; }
    }
    for (var i = 0; i < STOPS.length; i++) {
      if (!visible(STOPS[i].coords)) continue;
      var p = projection(STOPS[i].coords);
      var dx = p[0] - mx, dy = p[1] - my;
      if (dx * dx + dy * dy < 400) { flyTo(i); return; }
    }
  });

  window.addEventListener("resize", resize);

  // ---------- boot ----------
  // United-map style: land on the whole globe with the full route drawn,
  // slowly turning. Nothing moves until a stop is tapped (or ▶ starts the tour).
  d3.json("world.geo.json").then(function (world) {
    land = world;
    var s0 = STOPS[0].coords;
    projection.rotate([-s0[0] + 55, -18]); // SF near the left limb, route ahead
    zoomBoost = 1;
    resize();
    syncChips();
  });

  window.__tour = {
    flyTo: flyTo,
    flyToCity: flyToCity,
    cityHits: function () { return cityHits; },
    zoom: function () { return zoomBoost; },
    dive: enterDive,
    exitDive: exitDive,
    diveOn: function () { return dive.on; },
  };
})();
