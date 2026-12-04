/* Nazar Ops: Files page. Sensitive files (service accounts, certificates, keys) stored on this server (encrypted)
   and written into every deployment at the path you choose, next to the .env. */
(function () {
  "use strict";
  var O = window.OPS,
    h = O.h,
    icon = O.icon,
    api = O.api,
    toast = O.toast,
    fail = O.fail,
    busy = O.busy,
    modal = O.modal,
    F = O.fmt,
    chip = O.chip,
    can = O.can,
    BASE = O.base;

  var PRESETS = [
    ["Firebase service account", "config/firebase-service-account.json", "600"],
    ["Google credentials", "config/google-credentials.json", "600"],
    ["TLS certificate", "certs/server.crt", "644"],
    ["TLS private key", "certs/server.key", "600"],
    ["Apple .p8 key", "keys/AuthKey.p8", "600"],
  ];
  var MODES = [
    ["600", "600 · only the app user (recommended)"],
    ["640", "640 · app user + its group"],
    ["644", "644 · everyone can read"],
  ];

  function toB64(buf) {
    var bytes = new Uint8Array(buf),
      s = "",
      i,
      n = 0x8000;
    for (i = 0; i < bytes.length; i += n)
      s += String.fromCharCode.apply(null, bytes.subarray(i, i + n));
    return btoa(s);
  }

  O.pages.files = function (page, seg, ctx) {
    ctx.setTitle("Files");
    var box = h("div", { class: "card" }, O.skel(4)),
      info = h("div", { class: "card" });
    var state = { env_target: ".env", deploy_root: "", max_mb: 2 };
    page.append(
      h(
        "div",
        { class: "page-head" },
        h(
          "div",
          null,
          h("h2", null, "Secret files"),
          h(
            "p",
            null,
            "Sensitive files such as service-account JSON, certificates and keys. They are stored encrypted on this server and written into every new deployment at the path you choose, with the permissions you choose.",
          ),
        ),
        h("span", { class: "sp" }),
        can("admin")
          ? h(
              "button",
              {
                class: "btn primary",
                onclick: function () {
                  editDialog(null);
                },
              },
              icon("plus"),
              "Add file",
            )
          : null,
      ),
      info,
      box,
    );

    function where(path) {
      return (state.deploy_root || "<deploy folder>") + "/current/" + path;
    }

    function renderInfo() {
      info.replaceChildren(
        h("h3", null, icon("info"), "How it works"),
        h(
          "div",
          { class: "sub", style: { lineHeight: "1.6" } },
          "1. Add a file and give its path inside the app folder, for example ",
          h("code", { class: "inline" }, "config/firebase.json"),
          ". ",
          "2. On every deployment the file is written into the new release before it is uploaded or switched on, so a problem here never touches the running version. ",
          "3. The Deployments log shows each path, mode and checksum (never the content). The .env is managed separately in the Environment tab and is currently written to ",
          h("code", { class: "inline" }, state.env_target),
          ".",
        ),
      );
    }

    function load() {
      api("GET", "/api/files")
        .then(function (d) {
          state.env_target = d.env_target;
          state.deploy_root = d.deploy_root;
          state.max_mb = d.max_mb;
          renderInfo();
          if (!d.files.length) {
            box.replaceChildren(
              O.empty(
                "file",
                "No files yet",
                "Add a file and it will be placed in every deployment.",
                can("admin")
                  ? h(
                      "button",
                      {
                        class: "btn primary sm",
                        onclick: function () {
                          editDialog(null);
                        },
                      },
                      icon("plus"),
                      "Add file",
                    )
                  : null,
              ),
            );
            return;
          }
          box.replaceChildren(
            h(
              "h3",
              null,
              icon("file"),
              d.files.length + (d.files.length === 1 ? " file" : " files"),
            ),
            d.files.map(function (f) {
              return row(f);
            }),
          );
        })
        .catch(function (e) {
          box.replaceChildren(O.empty("alert", "Could not load", e.message));
        });
    }

    function row(f) {
      var actions = can("admin")
        ? [
            h(
              "button",
              {
                class: "btn sm",
                onclick: function () {
                  editDialog(f);
                },
              },
              "Edit",
            ),
            h(
              "button",
              {
                class: "btn sm ghost",
                title: "Show content (logged)",
                onclick: function () {
                  revealDialog(f);
                },
              },
              icon("eye"),
            ),
            h(
              "a",
              {
                class: "btn sm ghost",
                title: "Download (logged)",
                href: BASE + "/api/files/" + f.id + "/download",
              },
              icon("download"),
            ),
            h(
              "button",
              {
                class: "btn sm ghost",
                title: "Delete",
                onclick: function () {
                  del(f);
                },
              },
              icon("trash"),
            ),
          ]
        : null;
      return h(
        "div",
        {
          class: "row",
          style: {
            padding: "10px 0",
            borderBottom: "1px solid var(--line)",
            alignItems: "center",
            gap: "12px",
            flexWrap: "wrap",
          },
        },
        h(
          "div",
          { style: { minWidth: 0, flex: "1 1 260px" } },
          h(
            "div",
            null,
            h("code", { class: "inline" }, f.path),
            " ",
            f.enabled ? chip("success", "deployed") : chip("warn", "paused"),
          ),
          h(
            "div",
            { class: "sub" },
            (f.label && f.label !== f.path.split("/").pop()
              ? f.label + " · "
              : "") +
              "mode " +
              f.mode +
              " · " +
              F.bytes(f.size) +
              " · v" +
              f.version +
              " · sha " +
              f.sha +
              " · " +
              f.updated_by +
              " " +
              F.ago(f.updated_at) +
              (f.note ? " · " + f.note : ""),
          ),
        ),
        h("div", { class: "row", style: { gap: "6px" } }, actions),
      );
    }

    function del(f) {
      O.confirm(
        "Delete " + f.path + "?",
        "It is removed from the panel. Releases already deployed keep their copy; future deployments will not include it.",
        "Delete",
        true,
      ).then(function (y) {
        if (y)
          api("DELETE", "/api/files/" + f.id)
            .then(function () {
              toast("Deleted", "ok");
              load();
            })
            .catch(fail);
      });
    }

    function revealDialog(f) {
      api("POST", "/api/files/" + f.id + "/reveal")
        .then(function (r) {
          toast("Content shown. This was logged.", "info");
          modal(
            f.path,
            r.binary
              ? h(
                  "div",
                  { class: "sub" },
                  "This is a binary file (" +
                    F.bytes(r.size) +
                    "). Use the download button.",
                )
              : h(
                  "textarea",
                  {
                    readonly: true,
                    rows: 14,
                    spellcheck: false,
                    style: { minHeight: "260px", fontFamily: "monospace" },
                  },
                  r.text,
                ),
            function (close) {
              return [h("button", { class: "btn", onclick: close }, "Close")];
            },
            true,
          );
        })
        .catch(fail);
    }

    function editDialog(f) {
      var data = { b64: null, name: "" };
      var path = h("input", {
          type: "text",
          value: f ? f.path : "",
          placeholder: "config/firebase-service-account.json",
          spellcheck: false,
        }),
        label = h("input", {
          type: "text",
          value: f ? f.label : "",
          placeholder: "Optional name, e.g. Firebase admin",
        }),
        note = h("input", {
          type: "text",
          value: f ? f.note : "",
          placeholder: "Optional note",
        }),
        mode = h(
          "select",
          null,
          MODES.map(function (m) {
            return h("option", { value: m[0] }, m[1]);
          }),
        ),
        en = h("input", { type: "checkbox" }),
        ta = h("textarea", {
          rows: 8,
          spellcheck: false,
          placeholder: f
            ? "Leave empty to keep the current content"
            : "Paste the file content here, or choose a file above",
          style: { minHeight: "170px", fontFamily: "monospace" },
        }),
        picked = h("div", { class: "hint" }),
        file = h("input", { type: "file", hidden: true }),
        drop = h(
          "div",
          { class: "drop", tabindex: 0, role: "button" },
          icon("up"),
          h(
            "div",
            null,
            f
              ? "Drop a file to replace the content, or click to choose"
              : "Drop the file here, or click to choose",
          ),
        );
      mode.value = f ? f.mode : "600";
      en.checked = f ? f.enabled : true;
      function take(fl) {
        if (!fl) return;
        if (fl.size > state.max_mb * 1048576)
          return toast("File is larger than " + state.max_mb + " MB", "err");
        var r = new FileReader();
        r.onload = function () {
          data.b64 = toB64(r.result);
          data.name = fl.name;
          ta.value = "";
          picked.textContent =
            "Selected: " + fl.name + " (" + F.bytes(fl.size) + ")";
          if (!path.value.trim()) path.value = "config/" + fl.name;
          if (!label.value.trim()) label.value = fl.name;
        };
        r.readAsArrayBuffer(fl);
      }
      drop.onclick = function () {
        file.click();
      };
      file.onchange = function () {
        take(file.files[0]);
      };
      drop.ondragover = function (e) {
        e.preventDefault();
        drop.classList.add("over");
      };
      drop.ondragleave = function () {
        drop.classList.remove("over");
      };
      drop.ondrop = function (e) {
        e.preventDefault();
        drop.classList.remove("over");
        take(e.dataTransfer.files[0]);
      };
      ta.oninput = function () {
        if (ta.value) {
          data.b64 = null;
          picked.textContent = "";
        }
      };
      var presets = f
        ? null
        : h(
            "div",
            { class: "row wrap", style: { gap: "6px" } },
            h("span", { class: "sub" }, "Quick paths:"),
            PRESETS.map(function (p) {
              return h(
                "button",
                {
                  class: "btn sm ghost",
                  type: "button",
                  onclick: function () {
                    path.value = p[1];
                    mode.value = p[2];
                    if (!label.value) label.value = p[0];
                  },
                },
                p[0],
              );
            }),
          );
      modal(
        f ? "Edit " + f.path : "Add a secret file",
        h(
          "div",
          { class: "col" },
          drop,
          file,
          picked,
          h(
            "div",
            { class: "field" },
            h("label", null, "Content"),
            ta,
            h(
              "div",
              { class: "hint" },
              f
                ? "Existing content is never sent to your browser unless you press Reveal."
                : "Stored encrypted on this server. Maximum " +
                    state.max_mb +
                    " MB.",
            ),
          ),
          h(
            "div",
            { class: "field" },
            h("label", null, "Where to place it (inside the app folder)"),
            path,
            presets,
            h(
              "div",
              { class: "hint" },
              "Written to ",
              h("code", { class: "inline" }, where(path.value || "…")),
              '. Must be relative, without "..". The .env path (' +
                state.env_target +
                ") is reserved.",
            ),
          ),
          h("div", { class: "field" }, h("label", null, "Permissions"), mode),
          h("div", { class: "field" }, h("label", null, "Name"), label),
          h("div", { class: "field" }, h("label", null, "Note"), note),
          h(
            "label",
            { class: "row", style: { gap: "8px" } },
            en,
            "Include in every deployment",
          ),
        ),
        function (close) {
          var go = h(
            "button",
            { class: "btn primary" },
            f ? "Save changes" : "Add file",
          );
          go.onclick = function () {
            var body = {
              path: path.value,
              label: label.value,
              note: note.value,
              mode: mode.value,
              enabled: en.checked,
            };
            if (data.b64) {
              body.content = data.b64;
              body.content_b64 = true;
            } else if (ta.value) {
              body.content = ta.value;
              body.content_b64 = false;
            } else if (!f)
              return toast("Add the file content or choose a file", "err");
            if (!path.value.trim())
              return toast("Enter where the file should be placed", "err");
            busy(
              go,
              api(
                f ? "PUT" : "POST",
                "/api/files" + (f ? "/" + f.id : ""),
                body,
              )
                .then(function (r) {
                  close();
                  toast(
                    (f ? "Saved " : "Added ") +
                      r.path +
                      ". It is included from the next deployment.",
                    "ok",
                  );
                  load();
                })
                .catch(fail),
            );
          };
          return [h("button", { class: "btn", onclick: close }, "Cancel"), go];
        },
        true,
      );
    }
    load();
  };
})();
