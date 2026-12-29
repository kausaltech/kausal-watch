/*
 * Wagtail names a block after its first field that has any text, both in the outline of the page and in the heading of
 * the block. It counts dropdowns and checkboxes, so blocks would be called "- Select an option -", "Cards" (the style of
 * a category list) or "No". Leave them out, so that the block gets its name from its other fields or its type.
 *
 * This must run after Wagtail has registered the widgets and before it renders the blocks when the page has loaded.
 */
(function () {
  const telepath = window.telepath;
  if (!telepath) return;

  ['wagtail.widgets.Select', 'wagtail.widgets.CheckboxInput'].forEach((name) => {
    const Widget = telepath.constructors[name];
    if (!Widget) return;
    telepath.register(
      name,
      class extends Widget {
        render(...args) {
          const boundWidget = super.render(...args);
          boundWidget.getTextLabel = () => null;
          return boundWidget;
        }
      },
    );
  });
})();
