/* Date range picker for the SMS list (#60): one calendar, click a start day,
   then an end day. The server renders the trigger, the presets and the
   plain From / To inputs (the no-script fallback); this file only draws the
   month grid and writes the two inputs. Plain DOM, no dependencies.
   Document-level listeners keep it alive across HTMX swaps. */
(function () {
  var MONTHS = ["January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December"];
  var WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

  /* The open picker: its elements, the range shown, and the pick in progress. */
  var cur = null;

  /* A selector, set when this file's controls submit the form: after the swap
     the element it matches takes focus (the trigger, or the checked radio). */
  var refocus = null;

  /* ---- Days are ISO strings (YYYY-MM-DD); UTC dates do the arithmetic, so the
     browser's time zone never moves a day. Years stay within 1..9999, the
     range the server accepts; a move past either end stays on the same day. ---- */
  function pad(n) { return n < 10 ? "0" + n : "" + n; }
  function utc(y, m, d) {
    // Date.UTC reads years 0..99 as 1900..1999, so set the year on its own.
    var date = new Date(0);
    date.setUTCFullYear(y, m, d);
    return date;
  }
  function parse(day) { var p = day.split("-"); return utc(+p[0], +p[1] - 1, +p[2]); }
  function iso(d) { return ("000" + d.getUTCFullYear()).slice(-4) + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()); }
  function inRange(d) { return d.getUTCFullYear() >= 1 && d.getUTCFullYear() <= 9999; }
  function shift(day, days) {
    var d = parse(day);
    d.setUTCDate(d.getUTCDate() + days);
    return inRange(d) ? iso(d) : day;
  }
  function shiftMonth(day, months) {
    // Keep the day number, clamped to the shorter month (31 Jan -> 28 Feb).
    var d = parse(day), want = d.getUTCDate();
    d.setUTCDate(1);
    d.setUTCMonth(d.getUTCMonth() + months);
    if (!inRange(d)) return day;
    var last = utc(d.getUTCFullYear(), d.getUTCMonth() + 1, 0).getUTCDate();
    d.setUTCDate(Math.min(want, last));
    return iso(d);
  }
  function weekIndex(day) { return (parse(day).getUTCDay() + 6) % 7; } /* Monday = 0 */
  function monthKey(day) { return day.slice(0, 7); }

  /* ---- Drawing ---- */
  function icon(name) { return '<svg class="i" aria-hidden="true"><use href="#i-' + name + '"/></svg>'; }

  function build() {
    // The month of the focused day: header, weekday row, one row per week.
    var first = parse(monthKey(cur.focus) + "-01");
    var title = MONTHS[first.getUTCMonth()] + " " + first.getUTCFullYear();
    var html = '<div class="dp-h">' +
      '<button type="button" class="ib" data-dp-nav="-1" aria-label="Previous month">' + icon("chev-l") + "</button>" +
      '<b>' + title + "</b>" +
      '<button type="button" class="ib" data-dp-nav="1" aria-label="Next month">' + icon("chev-r") + "</button></div>" +
      '<table class="dp-t" role="grid" aria-label="' + title + '"><thead><tr>';
    WEEKDAYS.forEach(function (name) { html += '<th scope="col" abbr="' + name + '">' + name.slice(0, 2) + "</th>"; });
    html += "</tr></thead><tbody><tr>";

    // Blank cells up to the first weekday, then every day of the month.
    for (var pre = 0; pre < weekIndex(iso(first)); pre++) html += "<td></td>";
    var cursor = new Date(first.getTime());
    while (cursor.getUTCMonth() === first.getUTCMonth()) {
      var day = iso(cursor);
      var label = cursor.getUTCDate() + " " + MONTHS[cursor.getUTCMonth()] + " " + cursor.getUTCFullYear();
      var today = day === cur.today;
      html += '<td role="gridcell"><button type="button" class="dp-d' + (today ? " today" : "") + '" data-date="' + day +
        '" tabindex="-1" aria-label="' + label + (today ? ", today" : "") + '"' + (today ? ' aria-current="date"' : "") +
        ">" + cursor.getUTCDate() + "</button></td>";
      cursor.setUTCDate(cursor.getUTCDate() + 1);
      if (weekIndex(iso(cursor)) === 0 && cursor.getUTCMonth() === first.getUTCMonth()) html += "</tr><tr>";
    }
    cur.cal.innerHTML = html + "</tr></tbody></table>";
    paint();
  }

  function range() {
    // While picking, the band runs from the start to the hovered day; else
    // it is the applied range. An open range keeps null on its open side,
    // so only the bound that is set gets a cap.
    if (cur.pending) {
      var end = cur.hover || cur.start;
      return cur.start < end ? [cur.start, end] : [end, cur.start];
    }
    if (cur.from || cur.to) return [cur.from || null, cur.to || null];
    return null;
  }

  function paint() {
    // Mark caps and band on each cell without rebuilding the grid.
    var span = range();
    cur.cal.querySelectorAll(".dp-d").forEach(function (button) {
      var day = button.dataset.date, cell = button.parentNode;
      var isStart = !!span && day === span[0], isEnd = !!span && day === span[1];
      var mid = !!span && !!span[0] && !!span[1] && day > span[0] && day < span[1];
      cell.classList.toggle("dp-s", isStart);
      cell.classList.toggle("dp-e", isEnd);
      cell.classList.toggle("dp-m", mid);
      cell.setAttribute("aria-selected", isStart || isEnd || mid ? "true" : "false");
      button.tabIndex = day === cur.focus ? 0 : -1;
    });

    // The summary line asks for the end day while a pick is in progress.
    cur.sum.textContent = cur.pending ? "Now pick the end day" : cur.summary;
  }

  function focusDay(day) {
    // A day in another month redraws the grid first; then it takes focus.
    cur.focus = day;
    if (!cur.cal.querySelector('[data-date="' + day + '"]')) build(); else paint();
    cur.cal.querySelector('[data-date="' + day + '"]').focus();
  }

  /* ---- Opening, closing, picking ---- */
  function open(root) {
    // Only one picker is open at a time; start on the range's month.
    close(false);
    var pop = root.querySelector(".dp-pop");
    var from = root.dataset.from, to = root.dataset.to;
    cur = {
      root: root, btn: root.querySelector(".dp-btn"), pop: pop, cal: pop.querySelector(".dp-cal"),
      sum: pop.querySelector(".dp-sum"), summary: pop.querySelector(".dp-sum").textContent,
      today: root.dataset.today, from: from, to: to, pending: false, start: null, hover: null,
      focus: from || to || root.dataset.today
    };
    build();
    pop.classList.add("open");
    cur.btn.setAttribute("aria-expanded", "true");

    // Keyboard users land on the start day (or today).
    cur.cal.querySelector('[data-date="' + cur.focus + '"]').focus();
  }

  function close(restoreFocus) {
    // Shut the popover; Esc and the trigger give focus back, outside clicks do not.
    if (!cur) return;
    var picker = cur;
    cur = null;
    picker.pop.classList.remove("open");
    picker.btn.setAttribute("aria-expanded", "false");
    if (restoreFocus) picker.btn.focus();
  }

  function pick(day) {
    // The first click sets the start; the second sets the end and applies.
    if (!cur.pending) {
      cur.pending = true;
      cur.start = day;
      cur.hover = day;
      cur.focus = day;
      paint();
      return;
    }
    apply(day < cur.start ? day : cur.start, day < cur.start ? cur.start : day);
  }

  function apply(from, to) {
    // Write the two real inputs and submit the filter form (hx-boost makes it a swap).
    var root = cur.root, form = root.closest("form");
    root.querySelector('input[name="date_from"]').value = from;
    root.querySelector('input[name="date_to"]').value = to;
    close(false);

    // The swap removes the day that had focus, so ask for focus on the new trigger.
    refocus = ".sl-date .dp-btn";
    form.requestSubmit();
  }

  /* ---- Events ---- */
  document.addEventListener("click", function (event) {
    // The trigger opens or closes its popover.
    var trigger = event.target.closest(".dp-btn");
    if (trigger) {
      var root = trigger.closest("[data-dp]");
      if (cur && cur.root === root) close(true); else open(root);
      return;
    }
    if (!cur) return;

    // A day picks; the arrows move the month and keep focus on the arrow.
    var day = event.target.closest(".dp-d");
    if (day && cur.cal.contains(day)) { pick(day.dataset.date); return; }
    var nav = event.target.closest("[data-dp-nav]");
    if (nav && cur.cal.contains(nav)) {
      cur.focus = shiftMonth(cur.focus, +nav.dataset.dpNav);
      build();
      cur.cal.querySelector('[data-dp-nav="' + nav.dataset.dpNav + '"]').focus();
      return;
    }

    // A click anywhere else outside the picker closes it.
    if (!cur.root.contains(event.target)) close(false);
  });

  document.addEventListener("keydown", function (event) {
    if (!cur) return;

    // Esc closes from anywhere in the picker and returns focus to the trigger.
    if (event.key === "Escape" && cur.root.contains(event.target)) {
      event.preventDefault();
      close(true);
      return;
    }

    // Arrow keys walk the grid; Home/End jump to the week's ends, Page keys to other months.
    var button = event.target.closest && event.target.closest(".dp-d");
    if (!button || !cur.cal.contains(button)) return;
    var day = button.dataset.date, week = weekIndex(day), next = null;
    if (event.key === "ArrowLeft") next = shift(day, -1);
    else if (event.key === "ArrowRight") next = shift(day, 1);
    else if (event.key === "ArrowUp") next = shift(day, -7);
    else if (event.key === "ArrowDown") next = shift(day, 7);
    else if (event.key === "Home") next = shift(day, -week);
    else if (event.key === "End") next = shift(day, 6 - week);
    else if (event.key === "PageUp") next = shiftMonth(day, event.shiftKey ? -12 : -1);
    else if (event.key === "PageDown") next = shiftMonth(day, event.shiftKey ? 12 : 1);
    if (next) { event.preventDefault(); focusDay(next); }
  });

  document.addEventListener("mouseover", function (event) {
    // While the end day is pending, the band follows the pointer.
    if (!cur || !cur.pending) return;
    var day = event.target.closest && event.target.closest(".dp-d");
    if (day && cur.cal.contains(day) && cur.hover !== day.dataset.date) {
      cur.hover = day.dataset.date;
      paint();
    }
  });

  document.addEventListener("focusin", function (event) {
    if (!cur) return;

    // Focus leaving the picker (for example by Tab) closes it.
    if (!cur.root.contains(event.target)) { close(false); return; }

    // Keyboard focus on a day moves the pending band the same way the pointer does.
    var day = event.target.closest && event.target.closest(".dp-d");
    if (day && cur.pending && cur.hover !== day.dataset.date) {
      cur.hover = day.dataset.date;
      cur.focus = day.dataset.date;
      paint();
    }
  });

  document.body.addEventListener("htmx:afterSettle", function () {
    // After the new page loads, keep keyboard users on the control they used.
    if (!refocus) return;
    var target = document.querySelector(refocus);
    refocus = null;
    if (target) target.focus();
  });

  /* A failed request leaves the old page in place, so there is nothing to refocus. */
  ["htmx:responseError", "htmx:sendError"].forEach(function (name) {
    document.body.addEventListener(name, function () { refocus = null; });
  });

  document.addEventListener("change", function (event) {
    // The Received / Transaction toggle submits the form (base.html); its swap
    // would drop focus to the page, so return it to the checked radio.
    if (event.target.matches('.sl-date input[name="date_field"]')) {
      refocus = '.sl-date input[name="date_field"]:checked';
    }
  });
})();
