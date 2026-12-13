-- Version notice for papers published on the hub.
--
-- Reads the `hub` metadata that scripts/stage.py writes into each staged
-- paper's _metadata.yml (see _dev/interfaces.md, "Staged metadata"):
--
--   hub:
--     slug: some-paper
--     version: v1.2.0
--     archived: false
--     permanent: false
--     latest: { version: v1.2.0, path: some-paper/ }
--     versions:
--       - { version: v1.2.0, path: some-paper/v/v1.2.0/ }
--       - { version: v1.1.0, path: some-paper/v/v1.1.0/ }
--
-- * archived version: a callout at the top linking to the latest version;
-- * latest version of a paper that keeps versions: a one-line list of the
--   other versions;
-- * otherwise (hub pages, no `hub` field, non-HTML formats): no change.
--
-- `path` values are relative to the hub root; links are made relative to the
-- current page with quarto.project.offset.

local function str(x)
  if x == nil then return nil end
  local s = pandoc.utils.stringify(x)
  if s == "" then return nil end
  return s
end

local function truthy(x)
  if x == nil then return false end
  if type(x) == "boolean" then return x end
  local s = pandoc.utils.stringify(x)
  return s == "true" or s == "yes"
end

-- Link from the current page to a hub-root-relative folder path.
local function href(path)
  local offset = (quarto.project and quarto.project.offset) or "."
  if offset == "" then offset = "." end
  path = path:gsub("^/+", "")
  if path == "" then return offset .. "/" end
  return offset .. "/" .. path
end

local function link(text, path)
  return pandoc.Link({ pandoc.Str(text) }, href(path))
end

local function notice(meta)
  local hub = meta.hub
  if hub == nil or type(hub) ~= "table" then return nil end

  local current = str(hub.version)
  local latest = hub.latest
  local latest_version = latest and str(latest.version)
  -- versions.md describes `latest: {version, url}`; interfaces.md uses `path`.
  local latest_path = latest and (str(latest.path) or str(latest.url))

  if truthy(hub.archived) then
    if not (current and latest_version and latest_path) then return nil end
    local content = pandoc.Para({
      pandoc.Str("You're viewing " .. current .. "."), pandoc.Space(),
      pandoc.Str("The latest version is"), pandoc.Space(),
      link(latest_version, latest_path), pandoc.Str("."),
    })
    return quarto.Callout({
      type = "warning",
      appearance = "simple",
      content = { content },
      attr = pandoc.Attr("hub-version-notice"),
    })
  end

  local versions = hub.versions
  if versions == nil or type(versions) ~= "table" or #versions == 0 then
    return nil
  end
  local items = {}
  for _, v in ipairs(versions) do
    local vv, vp = str(v.version), str(v.path)
    if vv and vp and vv ~= current then
      if #items > 0 then
        table.insert(items, pandoc.Str(","))
        table.insert(items, pandoc.Space())
      end
      table.insert(items, link(vv, vp))
    end
  end
  if #items == 0 then return nil end
  local inlines = { pandoc.Str("Other"), pandoc.Space(),
    pandoc.Str("versions:"), pandoc.Space() }
  for _, x in ipairs(items) do table.insert(inlines, x) end
  return pandoc.Div({ pandoc.Para(inlines) },
    pandoc.Attr("hub-other-versions", { "hub-other-versions", "small", "text-body-secondary" }))
end

function Pandoc(doc)
  if not quarto.doc.is_format("html") then return nil end
  local block = notice(doc.meta)
  if block == nil then return nil end
  doc.blocks:insert(1, block)
  return doc
end
