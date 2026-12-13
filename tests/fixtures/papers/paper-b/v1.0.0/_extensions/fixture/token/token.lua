function Str(el)
  if el.text == "FILTERTOKEN" then
    return pandoc.Str("filtered-by-paper-extension")
  end
end
