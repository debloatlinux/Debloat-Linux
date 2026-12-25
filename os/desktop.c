/* Copyright (C) 2026 The Debloat Project */
/* SPDX-License-Identifier: GPL-3.0-only */
/* debloat-desktop: Debloat's own desktop.
 *
 * A Wayland compositor built on wlroots. Windows float: drag their title bars to
 * move them and their edges to resize them. The app search menu is part of the
 * desktop: it stays loaded, and Super shows it.
 *
 *   Super, Ctrl+Space, or a click on the background opens the app search
 *   Super              app search            Super+Q           close window
 *   Super+Enter        terminal              Super+F           full screen
 *   Super+Left/Right   fill half the screen  Super+Up/Down     fill the screen / undo
 *   Super+drag         move from anywhere    Super+right-drag  resize from anywhere
 *   Alt+Tab            next window           Super+Shift+E     log out
 *   Super+L            lock the screen       Super+T           themes
 *   Volume keys, or Super with - = and M for mute
 *   Super+1..9         workspace             Super+Shift+1..9  send window there
 *
 * SIGUSR1 writes the list of windows to the log, for tests and debugging.
 * SIGUSR2 shows the wallpaper of the theme that was just picked.
 * SIGRTMIN opens the app search, and the signal after it closes it.
 */
#define _GNU_SOURCE
#include <drm_fourcc.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <linux/input-event-codes.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <wayland-server-core.h>
#include <wlr/backend.h>
#include <wlr/backend/session.h>
#include <wlr/interfaces/wlr_buffer.h>
#include <wlr/render/allocator.h>
#include <wlr/render/wlr_renderer.h>
#include <wlr/types/wlr_compositor.h>
#include <wlr/types/wlr_cursor.h>
#include <wlr/types/wlr_cursor_shape_v1.h>
#include <wlr/types/wlr_linux_drm_syncobj_v1.h>
#include <wlr/types/wlr_data_device.h>
#include <wlr/types/wlr_fractional_scale_v1.h>
#include <wlr/types/wlr_input_device.h>
#include <wlr/types/wlr_keyboard.h>
#include <wlr/types/wlr_output.h>
#include <wlr/types/wlr_output_layout.h>
#include <wlr/types/wlr_pointer.h>
#include <wlr/types/wlr_presentation_time.h>
#include <wlr/types/wlr_primary_selection.h>
#include <wlr/types/wlr_primary_selection_v1.h>
#include <wlr/types/wlr_scene.h>
#include <wlr/types/wlr_seat.h>
#include <wlr/types/wlr_server_decoration.h>
#include <wlr/types/wlr_single_pixel_buffer_v1.h>
#include <wlr/types/wlr_subcompositor.h>
#include <wlr/types/wlr_viewporter.h>
#include <wlr/types/wlr_xcursor_manager.h>
#include <wlr/types/wlr_xdg_decoration_v1.h>
#include <wlr/types/wlr_xdg_output_v1.h>
#include <wlr/types/wlr_xdg_shell.h>
#include <wlr/util/log.h>
#include <wlr/xwayland.h>
#include <xkbcommon/xkbcommon.h>

#define MARGIN 24    /* space kept free around a new window */
#define CASCADE 32   /* how far each new window is moved from the last */
#define SMALLEST 120 /* no window can be made smaller than this */
#define EDGE 8       /* how far outside a window its edge can be grabbed */
#define CORNER 20    /* how much of an edge counts as the corner */
#define BORDER 2
#define MENU_ID "io.github.debloat.Menu"
#define MENU_COMMAND "MALLOC_ARENA_MAX=2 exec python3 /usr/lib/debloat/menu.py"
#define TERMINAL_COMMAND "exec foot"
#define LOCK_COMMAND "exec lock-screen >&2"
#define WALLPAPER_FILE "/usr/share/debloat/wallpaper-%s.raw"

static const float BACKGROUND[4] = { 0x11 / 255.f, 0x13 / 255.f, 0x1a / 255.f, 1 };
static const float FOCUSED[4] = { 0x7a / 255.f, 0xa2 / 255.f, 0xf7 / 255.f, 1 };
static const float UNFOCUSED[4] = { 0x2a / 255.f, 0x2e / 255.f, 0x3a / 255.f, 1 };

/* What gets drawn, from back to front. */
enum layer { LAYER_BACKGROUND, LAYER_WINDOWS, LAYER_FULLSCREEN, LAYER_MENU,
             LAYER_UNMANAGED, LAYER_DRAG, LAYER_NOTICE, LAYER_COUNT };

/* How much of the screen a window has been told to fill. */
enum fill { FILL_NONE, FILL_LEFT, FILL_RIGHT, FILL_SCREEN };

struct window {
    struct wl_list link;       /* in the order they opened */
    struct wl_list focus_link; /* most recently focused first */
    struct wlr_xdg_toplevel *xdg;        /* one of these two is set */
    struct wlr_xwayland_surface *x11;
    struct wlr_xdg_toplevel_decoration_v1 *decoration;
    struct wlr_scene_tree *frame, *content;
    struct wlr_scene_rect *borders[4];
    struct wlr_box box;    /* on screen, borders included */
    struct wlr_box normal; /* where to return to after filling the screen */
    enum fill fill;
    int workspace;
    bool mapped, fullscreen, unmanaged;
    struct wl_listener map, unmap, commit, destroy, request_fullscreen, request_maximize;
    struct wl_listener request_move, request_resize;
    struct wl_listener associate, dissociate, request_configure, request_activate, set_geometry;
    struct wl_listener decoration_mode, decoration_destroy;
};

struct popup {
    struct wlr_xdg_popup *xdg;
    struct wl_listener commit, destroy;
};

struct output {
    struct wlr_output *wlr;
    struct wl_listener frame, request_state, destroy;
};

struct keyboard {
    struct wlr_keyboard *wlr;
    struct wl_listener key, modifiers, destroy;
};

static struct wl_display *display;
static struct wl_event_loop *loop;
static struct wlr_backend *backend;
static struct wlr_session *session;
static struct wlr_renderer *renderer;
static struct wlr_allocator *allocator;
static struct wlr_scene *scene;
static struct wlr_scene_tree *layers[LAYER_COUNT];
static struct wlr_scene_output_layout *scene_layout;
static struct wlr_scene_rect *backdrop; /* a plain colour, for other screens or a missing wallpaper */
static struct wlr_scene_buffer *wallpaper;
static struct wlr_output_layout *layout;
static struct wlr_output *screen_output;
static struct wlr_box screen;
static struct wlr_seat *seat;
static struct wlr_cursor *cursor;
static struct wlr_xcursor_manager *cursor_theme;
static struct wlr_xwayland *xwayland;
static struct wl_list windows, focus_order;
static struct window *focused, *menu;
static struct window *notice; /* the card in the corner; it is not in the lists of windows */
static bool menu_visible, super_tapped;
static int workspace = 1;

/* A window being dragged or resized with the mouse. */
static struct {
    struct window *window;
    bool resizing, swallow_release;
    uint32_t edges;
    double x, y; /* where the pointer started */
    struct wlr_box start;
} grab;
static double press_x, press_y; /* where the mouse button went down */

#define LISTEN(signal, listener, handler) \
    do { (listener)->notify = (handler); wl_signal_add((signal), (listener)); } while (0)

/* Run a shell command without leaving a zombie or disturbing Xwayland's own child handling.
 * What it says goes to the given file, unless that is -1. */
static void run_to(const char *command, int output)
{
    pid_t pid = fork();
    if (pid == 0) {
        sigset_t none;
        sigemptyset(&none);
        sigprocmask(SIG_SETMASK, &none, NULL);
        setsid();
        if (fork() == 0) {
            if (output >= 0)
                dup2(output, STDOUT_FILENO);
            execl("/bin/sh", "sh", "-c", command, NULL);
            _exit(127);
        }
        _exit(0);
    }
    if (pid > 0)
        waitpid(pid, NULL, 0);
}

static void run(const char *command)
{
    run_to(command, -1);
}

/* --- windows ------------------------------------------------------------ */

static struct wlr_surface *surface_of(struct window *w)
{
    return w->xdg ? w->xdg->base->surface : w->x11->surface;
}

static bool on_screen(struct window *w)
{
    if (w == notice)
        return w->mapped;
    return w->mapped && (w == menu ? menu_visible : w->workspace == workspace);
}

static int border_of(struct window *w)
{
    return w->fullscreen || w == menu ? 0 : BORDER;
}

/* Whether the desktop decides the window's size, rather than the window itself. */
static bool size_is_fixed(struct window *w)
{
    return w->fullscreen || w->fill != FILL_NONE;
}

/* Put the window's contents and border where w->box says. */
static void draw(struct window *w)
{
    int border = border_of(w);
    struct wlr_box box = w->box;
    int width = box.width - 2 * border, height = box.height - 2 * border;
    if (width < 1 || height < 1)
        return;
    wlr_scene_node_set_position(&w->frame->node, box.x, box.y);
    wlr_scene_node_set_position(&w->content->node, border, border);

    const struct wlr_box edges[4] = {
        { 0, 0, box.width, border },
        { 0, box.height - border, box.width, border },
        { 0, border, border, height },
        { box.width - border, border, border, height },
    };
    for (int i = 0; i < 4; i++) {
        wlr_scene_node_set_enabled(&w->borders[i]->node, border > 0);
        wlr_scene_node_set_position(&w->borders[i]->node, edges[i].x, edges[i].y);
        wlr_scene_rect_set_size(w->borders[i], edges[i].width, edges[i].height);
    }

    /* Leave out shadows and anything else drawn outside the window proper. */
    struct wlr_box clip = { 0, 0, width, height };
    if (w->xdg) {
        struct wlr_box geometry;
        geometry = w->xdg->base->geometry;
        clip.x = geometry.x;
        clip.y = geometry.y;
    }
    wlr_scene_subsurface_tree_set_clip(&w->content->node, &clip);
}

/* Move a window and ask it to take a new size. Wayland windows answer later, in xdg_commit. */
static void set_box(struct window *w, struct wlr_box box)
{
    int border = border_of(w);
    int width = box.width - 2 * border, height = box.height - 2 * border;
    if (width < 1)
        width = 1;
    if (height < 1)
        height = 1;
    w->box = box;
    if (w->x11)
        wlr_xwayland_surface_configure(w->x11, box.x + border, box.y + border, width, height);
    else if (w->xdg->scheduled.width != width || w->xdg->scheduled.height != height)
        wlr_xdg_toplevel_set_size(w->xdg, width, height);
    draw(w);
}

/* The size the window currently wants, borders included. */
static void wanted_size(struct window *w, int *width, int *height)
{
    if (w->xdg) {
        struct wlr_box geometry;
        geometry = w->xdg->base->geometry;
        *width = geometry.width;
        *height = geometry.height;
    } else {
        *width = w->x11->width;
        *height = w->x11->height;
    }
    *width += 2 * border_of(w);
    *height += 2 * border_of(w);
}

/* Give a new window a spot: centred, a little lower and to the right of the last one. */
static void place_new(struct window *w)
{
    struct wlr_box box;
    wanted_size(w, &box.width, &box.height);
    bool shrink = box.width > screen.width - 2 * MARGIN || box.height > screen.height - 2 * MARGIN;
    if (box.width > screen.width - 2 * MARGIN)
        box.width = screen.width - 2 * MARGIN;
    if (box.height > screen.height - 2 * MARGIN)
        box.height = screen.height - 2 * MARGIN;
    box.x = screen.x + (screen.width - box.width) / 2;
    box.y = screen.y + (screen.height - box.height) / 2;

    bool dialog = w == menu || (w->xdg ? !!w->xdg->parent : !!w->x11->parent);
    if (!dialog) {
        struct window *other;
        int others = 0;
        wl_list_for_each(other, &windows, link)
            if (other != w && other != menu && other->workspace == w->workspace)
                others++;
        int offset = others % 6 * CASCADE;
        if (box.x + box.width + offset <= screen.x + screen.width - MARGIN)
            box.x += offset;
        if (box.y + box.height + offset <= screen.y + screen.height - MARGIN)
            box.y += offset;
    }
    w->normal = box;
    if (shrink || w->x11) {
        set_box(w, box);
    } else {
        w->box = box;
        draw(w);
    }
}

static void set_fill(struct window *w, enum fill fill)
{
    if (w->fullscreen)
        return;
    if (w->fill == FILL_NONE)
        w->normal = w->box;
    w->fill = fill;
    struct wlr_box box = screen;
    if (fill == FILL_NONE)
        box = w->normal;
    else if (fill != FILL_SCREEN)
        box.width = screen.width / 2;
    if (fill == FILL_RIGHT) {
        box.x += box.width;
        box.width = screen.width - box.width;
    }
    if (w->xdg) {
        const uint32_t sides = WLR_EDGE_TOP | WLR_EDGE_BOTTOM;
        wlr_xdg_toplevel_set_maximized(w->xdg, fill == FILL_SCREEN);
        wlr_xdg_toplevel_set_tiled(w->xdg, fill == FILL_LEFT ? sides | WLR_EDGE_LEFT :
                                   fill == FILL_RIGHT ? sides | WLR_EDGE_RIGHT : WLR_EDGE_NONE);
    } else {
        wlr_xwayland_surface_set_maximized(w->x11, fill == FILL_SCREEN, fill == FILL_SCREEN);
    }
    set_box(w, box);
}

/* Things also appear, move and close under a mouse that lies still. Without this, the next click
 * would go to whatever was there before. It waits until all changes are done. */
static void pointer_moved(uint32_t time);
static struct wl_event_source *looking_again;

static void look_again(void *data)
{
    struct timespec now;
    looking_again = NULL;
    clock_gettime(CLOCK_MONOTONIC, &now);
    pointer_moved(now.tv_sec * 1000 + now.tv_nsec / 1000000);
    wlr_seat_pointer_notify_frame(seat);
}

static void look_under_pointer(void)
{
    if (!looking_again)
        looking_again = wl_event_loop_add_idle(loop, look_again, NULL);
}

/* Notifications go in the corner, out of the way. */
static void place_notice(void)
{
    if (!notice)
        return;
    wanted_size(notice, &notice->box.width, &notice->box.height);
    notice->box.x = screen.x + screen.width - notice->box.width - MARGIN;
    notice->box.y = screen.y + MARGIN;
    draw(notice);
    look_under_pointer();
}

/* Show the windows of this workspace, each in the right layer. */
static void refresh(void)
{
    struct window *w;
    look_under_pointer();
    if (notice) { /* never in front of a game or a film */
        bool busy = false;
        wl_list_for_each(w, &windows, link)
            busy |= w->fullscreen && on_screen(w);
        wlr_scene_node_reparent(&notice->frame->node, layers[LAYER_NOTICE]);
        wlr_scene_node_set_enabled(&notice->frame->node, !busy);
    }
    wl_list_for_each(w, &windows, link) {
        wlr_scene_node_set_enabled(&w->frame->node, on_screen(w));
        wlr_scene_node_reparent(&w->frame->node,
            layers[w == menu ? LAYER_MENU : w->fullscreen ? LAYER_FULLSCREEN : LAYER_WINDOWS]);
    }
}

static void show_active(struct window *w, bool active)
{
    for (int i = 0; i < 4; i++)
        wlr_scene_rect_set_color(w->borders[i], active ? FOCUSED : UNFOCUSED);
    if (w->xdg) {
        if (w->xdg->base->initialized)
            wlr_xdg_toplevel_set_activated(w->xdg, active);
    } else {
        wlr_xwayland_surface_activate(w->x11, active);
        if (active)
            wlr_xwayland_surface_restack(w->x11, NULL, XCB_STACK_MODE_ABOVE);
    }
}

static void focus(struct window *w)
{
    if (w == focused)
        return;
    if (focused)
        show_active(focused, false);
    focused = w;
    look_under_pointer();
    if (!w) {
        wlr_seat_keyboard_notify_clear_focus(seat);
        return;
    }
    wl_list_remove(&w->focus_link);
    wl_list_insert(&focus_order, &w->focus_link);
    wlr_scene_node_raise_to_top(&w->frame->node);
    show_active(w, true);
    struct wlr_keyboard *keyboard = wlr_seat_get_keyboard(seat);
    if (keyboard)
        wlr_seat_keyboard_notify_enter(seat, surface_of(w), keyboard->keycodes,
                                       keyboard->num_keycodes, &keyboard->modifiers);
    else
        wlr_seat_keyboard_notify_enter(seat, surface_of(w), NULL, 0, NULL);
}

static void focus_most_recent(void)
{
    struct window *w;
    if (menu && on_screen(menu)) {
        focus(menu);
        return;
    }
    wl_list_for_each(w, &focus_order, focus_link)
        if (w != menu && on_screen(w)) {
            focus(w);
            return;
        }
    focus(NULL);
}

static void show_menu(bool visible)
{
    if (visible && !menu)
        run(MENU_COMMAND); /* it shows itself once it has loaded */
    menu_visible = visible;
    refresh();
    focus_most_recent();
}

static struct wl_client *owner_of(struct window *w)
{
    return wl_resource_get_client(surface_of(w)->resource);
}

/* The theme menu is part of the search, which opens it when it gets this. */
static void show_themes(void)
{
    pid_t pid;
    if (!menu) {
        show_menu(true);
        return;
    }
    wl_client_get_credentials(owner_of(menu), &pid, NULL, NULL);
    kill(pid, SIGUSR1);
}

static void window_mapped(struct window *w)
{
    w->mapped = true;
    if (w->xdg && menu && owner_of(w) == owner_of(menu)) { /* the search only opens one other window */
        notice = w;
        w->fullscreen = false;
        wl_list_init(&w->link);
        wl_list_init(&w->focus_link);
        place_notice();
        refresh();
        return;
    }
    w->workspace = workspace;
    if (!menu && w->xdg && w->xdg->app_id && !strcmp(w->xdg->app_id, MENU_ID))
        menu = w;
    else
        menu_visible = false;
    wl_list_insert(windows.prev, &w->link);
    wl_list_insert(&focus_order, &w->focus_link);
    place_new(w);
    if (w->fullscreen)
        set_box(w, screen);
    refresh();
    if (on_screen(w))
        focus(w);
}

static void window_unmapped(struct window *w)
{
    if (!w->mapped)
        return;
    w->mapped = false;
    wl_list_remove(&w->link);
    wl_list_remove(&w->focus_link);
    if (w == notice) {
        notice = NULL;
        wlr_scene_node_set_enabled(&w->frame->node, false);
        look_under_pointer();
        return;
    }
    if (w == focused)
        focused = NULL;
    if (w == grab.window)
        grab.window = NULL;
    if (w == menu) {
        menu = NULL;
        menu_visible = false;
    }
    wlr_scene_node_set_enabled(&w->frame->node, false);
    refresh();
    focus_most_recent();
}

static void close_window(struct window *w)
{
    if (w->xdg)
        wlr_xdg_toplevel_send_close(w->xdg);
    else
        wlr_xwayland_surface_close(w->x11);
}

static void set_fullscreen(struct window *w, bool fullscreen)
{
    if (w->mapped && fullscreen && !w->fullscreen && w->fill == FILL_NONE)
        w->normal = w->box;
    w->fullscreen = fullscreen;
    if (w->xdg)
        wlr_xdg_toplevel_set_fullscreen(w->xdg, fullscreen);
    else
        wlr_xwayland_surface_set_fullscreen(w->x11, fullscreen);
    if (!w->mapped)
        return;
    if (fullscreen)
        set_box(w, screen);
    else if (w->fill != FILL_NONE)
        set_fill(w, w->fill);
    else
        set_box(w, w->normal);
    refresh();
}

/* Start dragging or resizing with the mouse. */
static void start_grab(struct window *w, bool resizing, uint32_t edges, bool swallow_release)
{
    if (!w->mapped || w == menu || w == notice || w->fullscreen || grab.window)
        return;
    grab.x = press_x;
    grab.y = press_y;
    if (w->fill != FILL_NONE) {
        if (resizing)
            return;
        /* Pull it off the edge at its normal size, under the pointer. */
        w->normal.x = cursor->x - w->normal.width / 2;
        w->normal.y = cursor->y - 16;
        set_fill(w, FILL_NONE);
        grab.x = cursor->x;
        grab.y = cursor->y;
    }
    grab.window = w;
    grab.resizing = resizing;
    grab.swallow_release = swallow_release;
    grab.edges = edges;
    grab.start = w->box;
    if (swallow_release)
        wlr_seat_pointer_clear_focus(seat);
}

static void continue_grab(void)
{
    struct wlr_box box = grab.start;
    int dx = cursor->x - grab.x, dy = cursor->y - grab.y;
    if (!grab.resizing) {
        box.x += dx;
        box.y += dy;
        if (box.y < screen.y) /* keep the title bar reachable */
            box.y = screen.y;
        box.width = grab.window->box.width;
        box.height = grab.window->box.height;
        set_box(grab.window, box);
        return;
    }
    int width = box.width + (grab.edges & WLR_EDGE_RIGHT ? dx : grab.edges & WLR_EDGE_LEFT ? -dx : 0);
    int height = box.height + (grab.edges & WLR_EDGE_BOTTOM ? dy : grab.edges & WLR_EDGE_TOP ? -dy : 0);
    if (width < SMALLEST)
        width = SMALLEST;
    if (height < SMALLEST)
        height = SMALLEST;
    if (grab.window->xdg) { /* xdg_commit moves the edges once the window has redrawn */
        wlr_xdg_toplevel_set_size(grab.window->xdg, width - 2 * BORDER, height - 2 * BORDER);
        return;
    }
    if (grab.edges & WLR_EDGE_LEFT)
        box.x += box.width - width;
    if (grab.edges & WLR_EDGE_TOP)
        box.y += box.height - height;
    box.width = width;
    box.height = height;
    set_box(grab.window, box);
}

/* Dropping a window against an edge of the screen makes it fill that side. */
static void finish_grab(void)
{
    struct window *w = grab.window;
    bool moved = !grab.resizing && (cursor->x != grab.x || cursor->y != grab.y);
    enum fill fill = !moved ? FILL_NONE :
        cursor->x <= screen.x + 1 ? FILL_LEFT :
        cursor->x >= screen.x + screen.width - 2 ? FILL_RIGHT :
        cursor->y <= screen.y + 1 ? FILL_SCREEN : FILL_NONE;
    grab.window = NULL;
    if (fill != FILL_NONE) {
        w->box = grab.start; /* undoing it returns to before the drag, not the screen's edge */
        set_fill(w, fill);
    }
}

static void make_frame(struct window *w)
{
    w->frame = wlr_scene_tree_create(layers[LAYER_WINDOWS]);
    w->frame->node.data = w;
    wlr_scene_node_set_enabled(&w->frame->node, false);
    for (int i = 0; i < 4; i++)
        w->borders[i] = wlr_scene_rect_create(w->frame, 0, 0, UNFOCUSED);
}

/* --- Wayland windows ---------------------------------------------------- */

static void apply_decoration(struct window *w)
{
    if (w->decoration && w->xdg->base->initialized)
        wlr_xdg_toplevel_decoration_v1_set_mode(w->decoration,
            WLR_XDG_TOPLEVEL_DECORATION_V1_MODE_CLIENT_SIDE);
}

/* Ask a Wayland window to resize and it says it will get back to you. Through a committee. The
 * committee is this function. */
static void xdg_commit(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, commit);
    if (w->xdg->base->initial_commit) {
        apply_decoration(w);
        wlr_xdg_toplevel_set_size(w->xdg, 0, 0); /* let the window suggest a size */
        return;
    }
    if (!w->mapped)
        return;
    if (w == notice) {
        place_notice();
        return;
    }
    int width, height;
    wanted_size(w, &width, &height);
    if (!size_is_fixed(w) && (width != w->box.width || height != w->box.height)) {
        if (w == menu) {
            w->box.x = screen.x + (screen.width - width) / 2;
            w->box.y = screen.y + (screen.height - height) / 2;
        } else if (w == grab.window && grab.resizing) {
            /* Keep the opposite edge still. */
            if (grab.edges & WLR_EDGE_LEFT)
                w->box.x = grab.start.x + grab.start.width - width;
            if (grab.edges & WLR_EDGE_TOP)
                w->box.y = grab.start.y + grab.start.height - height;
        }
        w->box.width = width;
        w->box.height = height;
    }
    draw(w);
}

static void xdg_map(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, map);
    w->fullscreen = w->xdg->requested.fullscreen;
    window_mapped(w);
}

static void handle_unmap(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, unmap);
    window_unmapped(w);
}

static void xdg_request_fullscreen(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_fullscreen);
    if (w->xdg->base->initialized && w != notice)
        set_fullscreen(w, w->xdg->requested.fullscreen);
}

static void xdg_request_maximize(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_maximize);
    if (!w->xdg->base->initialized)
        return;
    if (w->mapped && w != menu && w != notice)
        set_fill(w, w->xdg->requested.maximized ? FILL_SCREEN : FILL_NONE);
    wlr_xdg_surface_schedule_configure(w->xdg->base); /* the protocol wants an answer either way */
}

/* Only the window being clicked may start a drag. */
static bool may_grab(struct window *w)
{
    return seat->pointer_state.button_count > 0 && seat->pointer_state.focused_surface &&
        wl_resource_get_client(seat->pointer_state.focused_surface->resource) ==
        wl_resource_get_client(surface_of(w)->resource);
}

static void request_move(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_move);
    if (w->mapped && !w->unmanaged && may_grab(w))
        start_grab(w, false, 0, false);
}

static void xdg_request_resize(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_resize);
    struct wlr_xdg_toplevel_resize_event *event = data;
    if (w->mapped && may_grab(w))
        start_grab(w, true, event->edges, false);
}

static void xdg_destroy(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, destroy);
    window_unmapped(w);
    wl_list_remove(&w->map.link);
    wl_list_remove(&w->unmap.link);
    wl_list_remove(&w->commit.link);
    wl_list_remove(&w->destroy.link);
    wl_list_remove(&w->request_fullscreen.link);
    wl_list_remove(&w->request_maximize.link);
    wl_list_remove(&w->request_move.link);
    wl_list_remove(&w->request_resize.link);
    if (w->decoration) {
        wl_list_remove(&w->decoration_mode.link);
        wl_list_remove(&w->decoration_destroy.link);
    }
    wlr_scene_node_destroy(&w->frame->node);
    free(w);
}

static void new_xdg_toplevel(struct wl_listener *listener, void *data)
{
    struct window *w = calloc(1, sizeof *w);
    w->xdg = data;
    w->xdg->base->data = w;
    make_frame(w);
    w->content = wlr_scene_xdg_surface_create(w->frame, w->xdg->base);
    struct wlr_surface *surface = w->xdg->base->surface;
    LISTEN(&surface->events.map, &w->map, xdg_map);
    LISTEN(&surface->events.unmap, &w->unmap, handle_unmap);
    LISTEN(&surface->events.commit, &w->commit, xdg_commit);
    LISTEN(&w->xdg->events.destroy, &w->destroy, xdg_destroy);
    LISTEN(&w->xdg->events.request_fullscreen, &w->request_fullscreen, xdg_request_fullscreen);
    LISTEN(&w->xdg->events.request_maximize, &w->request_maximize, xdg_request_maximize);
    LISTEN(&w->xdg->events.request_move, &w->request_move, request_move);
    LISTEN(&w->xdg->events.request_resize, &w->request_resize, xdg_request_resize);
}

static void decoration_mode(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, decoration_mode);
    apply_decoration(w);
}

static void decoration_destroy(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, decoration_destroy);
    wl_list_remove(&w->decoration_mode.link);
    wl_list_remove(&w->decoration_destroy.link);
    w->decoration = NULL;
}

/* Apps draw their own title bars, which is what you drag. */
static void new_decoration(struct wl_listener *listener, void *data)
{
    struct wlr_xdg_toplevel_decoration_v1 *decoration = data;
    struct window *w = decoration->toplevel->base->data;
    w->decoration = decoration;
    LISTEN(&decoration->events.request_mode, &w->decoration_mode, decoration_mode);
    LISTEN(&decoration->events.destroy, &w->decoration_destroy, decoration_destroy);
    apply_decoration(w);
}

static void popup_commit(struct wl_listener *listener, void *data)
{
    struct popup *p = wl_container_of(listener, p, commit);
    if (!p->xdg->base->initial_commit)
        return;
    /* Keep it on screen: find the window it belongs to. */
    struct wlr_xdg_surface *parent = wlr_xdg_surface_try_from_wlr_surface(p->xdg->parent);
    while (parent && parent->role == WLR_XDG_SURFACE_ROLE_POPUP)
        parent = wlr_xdg_surface_try_from_wlr_surface(parent->popup->parent);
    if (parent && parent->role == WLR_XDG_SURFACE_ROLE_TOPLEVEL) {
        struct window *w = parent->data;
        int x, y;
        wlr_scene_node_coords(&w->content->node, &x, &y);
        struct wlr_box space = { screen.x - x, screen.y - y, screen.width, screen.height };
        wlr_xdg_popup_unconstrain_from_box(p->xdg, &space);
    }
    wlr_xdg_surface_schedule_configure(p->xdg->base);
}

static void popup_destroy(struct wl_listener *listener, void *data)
{
    struct popup *p = wl_container_of(listener, p, destroy);
    wl_list_remove(&p->commit.link);
    wl_list_remove(&p->destroy.link);
    free(p);
}

static void new_xdg_popup(struct wl_listener *listener, void *data)
{
    struct wlr_xdg_popup *xdg = data;
    struct wlr_xdg_surface *parent = xdg->parent ? wlr_xdg_surface_try_from_wlr_surface(xdg->parent) : NULL;
    if (!parent)
        return;
    struct wlr_scene_tree *tree = parent->role == WLR_XDG_SURFACE_ROLE_TOPLEVEL
        ? ((struct window *)parent->data)->content : parent->data;
    xdg->base->data = wlr_scene_xdg_surface_create(tree, xdg->base);
    struct popup *p = calloc(1, sizeof *p);
    p->xdg = xdg;
    LISTEN(&xdg->base->surface->events.commit, &p->commit, popup_commit);
    LISTEN(&xdg->events.destroy, &p->destroy, popup_destroy);
}

/* --- X11 windows, for apps that do not speak Wayland --------------------- */

static void x11_map(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, map);
    w->unmanaged = w->x11->override_redirect; /* menus and tooltips place themselves */
    if (w->unmanaged) {
        w->content = wlr_scene_subsurface_tree_create(layers[LAYER_UNMANAGED], w->x11->surface);
        wlr_scene_node_set_position(&w->content->node, w->x11->x, w->x11->y);
        struct wlr_keyboard *keyboard = wlr_seat_get_keyboard(seat);
        if (keyboard && wlr_xwayland_surface_override_redirect_wants_focus(w->x11))
            wlr_seat_keyboard_notify_enter(seat, w->x11->surface, keyboard->keycodes,
                                           keyboard->num_keycodes, &keyboard->modifiers);
        return;
    }
    make_frame(w);
    w->content = wlr_scene_subsurface_tree_create(w->frame, w->x11->surface);
    w->fullscreen = w->x11->fullscreen;
    window_mapped(w);
}

static void x11_unmap(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, unmap);
    if (w->unmanaged) {
        wlr_scene_node_destroy(&w->content->node);
        if (focused && seat->keyboard_state.focused_surface == w->x11->surface) {
            struct window *back = focused;
            focused = NULL;
            focus(back);
        }
    } else {
        window_unmapped(w);
        wlr_scene_node_destroy(&w->frame->node);
    }
    w->frame = w->content = NULL;
}

static void x11_associate(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, associate);
    LISTEN(&w->x11->surface->events.map, &w->map, x11_map);
    LISTEN(&w->x11->surface->events.unmap, &w->unmap, x11_unmap);
}

static void x11_dissociate(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, dissociate);
    wl_list_remove(&w->map.link);
    wl_list_remove(&w->unmap.link);
}

static void x11_request_configure(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_configure);
    struct wlr_xwayland_surface_configure_event *event = data;
    if (w->mapped && !w->unmanaged) {
        struct wlr_box box = { event->x - BORDER, event->y - BORDER,
                               event->width + 2 * BORDER, event->height + 2 * BORDER };
        set_box(w, size_is_fixed(w) ? w->box : box);
        return;
    }
    wlr_xwayland_surface_configure(w->x11, event->x, event->y, event->width, event->height);
}

static void x11_request_resize(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_resize);
    struct wlr_xwayland_resize_event *event = data;
    if (w->mapped && !w->unmanaged && may_grab(w))
        start_grab(w, true, event->edges, false);
}

static void x11_request_maximize(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_maximize);
    if (w->mapped && !w->unmanaged)
        set_fill(w, w->x11->maximized_vert && w->x11->maximized_horz ? FILL_SCREEN : FILL_NONE);
}

static void x11_set_geometry(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, set_geometry);
    if (w->unmanaged && w->content)
        wlr_scene_node_set_position(&w->content->node, w->x11->x, w->x11->y);
}

static void x11_request_activate(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_activate);
    if (w->mapped && !w->unmanaged && on_screen(w) && !menu_visible)
        focus(w);
}

static void x11_request_fullscreen(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, request_fullscreen);
    if (!w->unmanaged)
        set_fullscreen(w, w->x11->fullscreen);
}

static void x11_destroy(struct wl_listener *listener, void *data)
{
    struct window *w = wl_container_of(listener, w, destroy);
    wl_list_remove(&w->associate.link);
    wl_list_remove(&w->dissociate.link);
    wl_list_remove(&w->destroy.link);
    wl_list_remove(&w->request_configure.link);
    wl_list_remove(&w->request_activate.link);
    wl_list_remove(&w->request_fullscreen.link);
    wl_list_remove(&w->set_geometry.link);
    wl_list_remove(&w->request_move.link);
    wl_list_remove(&w->request_resize.link);
    wl_list_remove(&w->request_maximize.link);
    free(w);
}

static void new_x11_surface(struct wl_listener *listener, void *data)
{
    struct window *w = calloc(1, sizeof *w);
    w->x11 = data;
    LISTEN(&w->x11->events.associate, &w->associate, x11_associate);
    LISTEN(&w->x11->events.dissociate, &w->dissociate, x11_dissociate);
    LISTEN(&w->x11->events.destroy, &w->destroy, x11_destroy);
    LISTEN(&w->x11->events.request_configure, &w->request_configure, x11_request_configure);
    LISTEN(&w->x11->events.request_activate, &w->request_activate, x11_request_activate);
    LISTEN(&w->x11->events.request_fullscreen, &w->request_fullscreen, x11_request_fullscreen);
    LISTEN(&w->x11->events.set_geometry, &w->set_geometry, x11_set_geometry);
    LISTEN(&w->x11->events.request_move, &w->request_move, request_move);
    LISTEN(&w->x11->events.request_resize, &w->request_resize, x11_request_resize);
    LISTEN(&w->x11->events.request_maximize, &w->request_maximize, x11_request_maximize);
}

static void xwayland_ready(struct wl_listener *listener, void *data)
{
    wlr_xwayland_set_seat(xwayland, seat);
}

/* --- volume ------------------------------------------------------------- */

#define VOLUME_WIDTH 240
#define VOLUME_HEIGHT 8
#define VOLUME_PADDING 14

static struct {
    struct wlr_scene_tree *notice;
    struct wlr_scene_rect *level;
    struct wl_event_source *hide, *repeat, *answer;
    const char *command; /* what the key being held down does */
} volume;

/* The volume command replies with a number, and "muted" if it is. Show that as a bar. */
static int volume_answered(int fd, uint32_t mask, void *data)
{
    static const float muted[4] = { 0x5a / 255.f, 0x60 / 255.f, 0x75 / 255.f, 1 };
    char text[32] = "";
    int level = -1;
    if (read(fd, text, sizeof text - 1) > 0)
        sscanf(text, "%d", &level);
    wl_event_source_remove(volume.answer);
    volume.answer = NULL;
    close(fd);
    if (level < 0 || level > 100)
        return 0;
    wlr_scene_rect_set_size(volume.level, VOLUME_WIDTH * level / 100, VOLUME_HEIGHT);
    wlr_scene_rect_set_color(volume.level, strstr(text, "muted") ? muted : FOCUSED);
    wlr_scene_node_set_position(&volume.notice->node,
        screen.x + (screen.width - VOLUME_WIDTH) / 2 - VOLUME_PADDING, screen.y + screen.height - 90);
    wlr_scene_node_set_enabled(&volume.notice->node, true);
    wl_event_source_timer_update(volume.hide, 1200);
    return 0;
}

static void run_volume(void)
{
    int ends[2];
    if (!volume.command || volume.answer || pipe2(ends, O_CLOEXEC))
        return;
    run_to(volume.command, ends[1]);
    close(ends[1]);
    volume.answer = wl_event_loop_add_fd(loop, ends[0], WL_EVENT_READABLE, volume_answered, NULL);
}

static void change_volume(const char *command, bool repeat)
{
    volume.command = command;
    run_volume();
    wl_event_source_timer_update(volume.repeat, repeat ? 400 : 0);
}

static int volume_repeat(void *data)
{
    run_volume();
    wl_event_source_timer_update(volume.repeat, volume.command ? 60 : 0);
    return 0;
}

static int volume_hide(void *data)
{
    wlr_scene_node_set_enabled(&volume.notice->node, false);
    return 0;
}

static void make_volume(void)
{
    static const float panel[4] = { 0x1a / 255.f, 0x1d / 255.f, 0x27 / 255.f, 1 };
    volume.notice = wlr_scene_tree_create(layers[LAYER_NOTICE]);
    wlr_scene_rect_create(volume.notice, VOLUME_WIDTH + 2 * VOLUME_PADDING,
                          VOLUME_HEIGHT + 2 * VOLUME_PADDING, panel);
    struct wlr_scene_rect *trough =
        wlr_scene_rect_create(volume.notice, VOLUME_WIDTH, VOLUME_HEIGHT, UNFOCUSED);
    volume.level = wlr_scene_rect_create(volume.notice, 0, VOLUME_HEIGHT, FOCUSED);
    wlr_scene_node_set_position(&trough->node, VOLUME_PADDING, VOLUME_PADDING);
    wlr_scene_node_set_position(&volume.level->node, VOLUME_PADDING, VOLUME_PADDING);
    wlr_scene_node_set_enabled(&volume.notice->node, false);
    volume.hide = wl_event_loop_add_timer(loop, volume_hide, NULL);
    volume.repeat = wl_event_loop_add_timer(loop, volume_repeat, NULL);
}

/* --- keyboard ----------------------------------------------------------- */

/* Go through this workspace's windows in the order they were opened. */
static void next_window(void)
{
    struct wl_list *start = focused && focused != menu ? &focused->link : &windows;
    for (struct wl_list *at = start->next; at != start; at = at->next) {
        if (at == &windows)
            continue;
        struct window *w = wl_container_of(at, w, link);
        if (w != menu && on_screen(w)) {
            menu_visible = false;
            refresh();
            focus(w);
            return;
        }
    }
}

static void switch_workspace(int number)
{
    workspace = number;
    menu_visible = false;
    refresh();
    focus_most_recent();
}

/* Handle a key pressed together with Super. Every such key belongs to the desktop. */
static void shortcut(xkb_keysym_t key, bool shift)
{
    struct window *w = focused == menu ? NULL : focused;
    switch (key) {
    case XKB_KEY_space:  show_menu(!menu_visible); break;
    case XKB_KEY_Return: run(TERMINAL_COMMAND); break;
    case XKB_KEY_q:      if (w) close_window(w); break;
    case XKB_KEY_f:      if (w) set_fullscreen(w, !w->fullscreen); break;
    case XKB_KEY_equal:  change_volume("volume up", true); break;
    case XKB_KEY_minus:  change_volume("volume down", true); break;
    case XKB_KEY_m:      change_volume("volume mute", false); break;
    case XKB_KEY_l:      run(LOCK_COMMAND); break;
    case XKB_KEY_t:      show_themes(); break;
    case XKB_KEY_e:      if (shift) wl_display_terminate(display); break;
    case XKB_KEY_Left:   if (w) set_fill(w, FILL_LEFT); break;
    case XKB_KEY_Right:  if (w) set_fill(w, FILL_RIGHT); break;
    case XKB_KEY_Up:     if (w) set_fill(w, FILL_SCREEN); break;
    case XKB_KEY_Down:   if (w) set_fill(w, FILL_NONE); break;
    default:
        if (key < XKB_KEY_1 || key > XKB_KEY_9)
            break;
        if (shift && w) {
            w->workspace = key - XKB_KEY_0;
            focused = NULL;
            show_active(w, false);
            refresh();
            focus_most_recent();
        } else if (!shift) {
            switch_workspace(key - XKB_KEY_0);
        }
    }
}

static void keyboard_key(struct wl_listener *listener, void *data)
{
    struct keyboard *k = wl_container_of(listener, k, key);
    struct wlr_keyboard_key_event *event = data;
    bool pressed = event->state == WL_KEYBOARD_KEY_STATE_PRESSED;
    xkb_keycode_t code = event->keycode + 8;
    xkb_keysym_t symbol = xkb_state_key_get_one_sym(k->wlr->xkb_state, code);
    uint32_t modifiers = wlr_keyboard_get_modifiers(k->wlr);

    if (symbol == XKB_KEY_Super_L || symbol == XKB_KEY_Super_R) {
        /* Super pressed and released on its own opens or closes the menu. */
        if (!pressed && super_tapped)
            show_menu(!menu_visible);
        super_tapped = pressed;
        return;
    }
    if (!pressed)
        volume.command = NULL; /* letting go stops it repeating */
    if (pressed) {
        super_tapped = false;
        switch (symbol) {
        case XKB_KEY_XF86AudioRaiseVolume: change_volume("volume up", true); return;
        case XKB_KEY_XF86AudioLowerVolume: change_volume("volume down", true); return;
        case XKB_KEY_XF86AudioMute:        change_volume("volume mute", false); return;
        }
        if (symbol >= XKB_KEY_XF86Switch_VT_1 && symbol <= XKB_KEY_XF86Switch_VT_12) {
            if (session)
                wlr_session_change_vt(session, symbol - XKB_KEY_XF86Switch_VT_1 + 1);
            return;
        }
        if (modifiers & WLR_MODIFIER_LOGO) {
            /* Look at the plain key, so Shift+1 is still "1". */
            const xkb_keysym_t *plain;
            xkb_layout_index_t group = xkb_state_key_get_layout(k->wlr->xkb_state, code);
            if (xkb_keymap_key_get_syms_by_level(k->wlr->keymap, code, group, 0, &plain) == 1)
                shortcut(plain[0], modifiers & WLR_MODIFIER_SHIFT);
            return;
        }
        /* For when Super belongs to someone else, as in a virtual machine's window. */
        if (symbol == XKB_KEY_space && modifiers == WLR_MODIFIER_CTRL) {
            show_menu(!menu_visible);
            return;
        }
        if (symbol == XKB_KEY_Tab && (modifiers & WLR_MODIFIER_ALT)) {
            next_window();
            return;
        }
        if (symbol == XKB_KEY_Escape && menu_visible) {
            show_menu(false);
            return;
        }
    }
    wlr_seat_set_keyboard(seat, k->wlr);
    wlr_seat_keyboard_notify_key(seat, event->time_msec, event->keycode, event->state);
}

static void keyboard_modifiers(struct wl_listener *listener, void *data)
{
    struct keyboard *k = wl_container_of(listener, k, modifiers);
    wlr_seat_set_keyboard(seat, k->wlr);
    wlr_seat_keyboard_notify_modifiers(seat, &k->wlr->modifiers);
}

static void keyboard_destroy(struct wl_listener *listener, void *data)
{
    struct keyboard *k = wl_container_of(listener, k, destroy);
    wl_list_remove(&k->key.link);
    wl_list_remove(&k->modifiers.link);
    wl_list_remove(&k->destroy.link);
    free(k);
}

static void new_input(struct wl_listener *listener, void *data)
{
    struct wlr_input_device *device = data;
    if (device->type == WLR_INPUT_DEVICE_POINTER) {
        wlr_cursor_attach_input_device(cursor, device);
        return;
    }
    if (device->type != WLR_INPUT_DEVICE_KEYBOARD)
        return;
    struct keyboard *k = calloc(1, sizeof *k);
    k->wlr = wlr_keyboard_from_input_device(device);
    /* With no names given, the layout comes from XKB_DEFAULT_LAYOUT. */
    struct xkb_context *context = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    struct xkb_keymap *keymap = xkb_keymap_new_from_names(context, NULL, XKB_KEYMAP_COMPILE_NO_FLAGS);
    if (!keymap) { /* a layout that does not exist must not leave the user without keys */
        struct xkb_rule_names us = { .layout = "us" };
        keymap = xkb_keymap_new_from_names(context, &us, XKB_KEYMAP_COMPILE_NO_FLAGS);
    }
    bool usable = keymap && wlr_keyboard_set_keymap(k->wlr, keymap);
    xkb_keymap_unref(keymap);
    xkb_context_unref(context);
    if (!usable) {
        wlr_log(WLR_ERROR, "keyboard %s cannot be used", device->name);
        free(k);
        return;
    }
    wlr_keyboard_set_repeat_info(k->wlr, 25, 400);
    LISTEN(&k->wlr->events.key, &k->key, keyboard_key);
    LISTEN(&k->wlr->events.modifiers, &k->modifiers, keyboard_modifiers);
    LISTEN(&device->events.destroy, &k->destroy, keyboard_destroy);
    wlr_seat_set_keyboard(seat, k->wlr);
}

/* --- mouse -------------------------------------------------------------- */

/* The window under the pointer, and the exact surface and position within it. */
static struct window *window_under_pointer(struct wlr_surface **surface, double *x, double *y)
{
    *surface = NULL;
    struct wlr_scene_node *node = wlr_scene_node_at(&scene->tree.node, cursor->x, cursor->y, x, y);
    if (!node)
        return NULL;
    if (node->type == WLR_SCENE_NODE_BUFFER) {
        struct wlr_scene_surface *found = wlr_scene_surface_try_from_buffer(wlr_scene_buffer_from_node(node));
        if (found)
            *surface = found->surface;
    }
    for (struct wlr_scene_tree *tree = node->parent; tree; tree = tree->node.parent)
        if (tree->node.data)
            return tree->node.data;
    return NULL;
}

/* The window whose edge is under the pointer, and which edges those are. */
static struct window *edge_under_pointer(uint32_t *edges)
{
    struct window *w;
    if (menu_visible)
        return NULL;
    if (notice && notice->frame->node.enabled && wlr_box_contains_point(&notice->box, cursor->x, cursor->y))
        return NULL;
    wl_list_for_each(w, &focus_order, focus_link) { /* front to back */
        if (w == menu || !on_screen(w))
            continue;
        double left = cursor->x - w->box.x, right = w->box.x + w->box.width - cursor->x;
        double top = cursor->y - w->box.y, bottom = w->box.y + w->box.height - cursor->y;
        if (left >= BORDER && right > BORDER && top >= BORDER && bottom > BORDER)
            return NULL; /* inside this window, which covers the ones behind it */
        if (left < -EDGE || right < -EDGE || top < -EDGE || bottom < -EDGE)
            continue;
        if (size_is_fixed(w))
            return NULL;
        *edges = (left < CORNER ? WLR_EDGE_LEFT : right < CORNER ? WLR_EDGE_RIGHT : 0) |
                 (top < CORNER ? WLR_EDGE_TOP : bottom < CORNER ? WLR_EDGE_BOTTOM : 0);
        return w;
    }
    return NULL;
}

static const char *resize_cursor(uint32_t edges)
{
    switch (edges) {
    case WLR_EDGE_TOP:                      return "top_side";
    case WLR_EDGE_BOTTOM:                   return "bottom_side";
    case WLR_EDGE_LEFT:                     return "left_side";
    case WLR_EDGE_RIGHT:                    return "right_side";
    case WLR_EDGE_TOP | WLR_EDGE_LEFT:      return "top_left_corner";
    case WLR_EDGE_TOP | WLR_EDGE_RIGHT:     return "top_right_corner";
    case WLR_EDGE_BOTTOM | WLR_EDGE_LEFT:   return "bottom_left_corner";
    default:                                return "bottom_right_corner";
    }
}

/* Where the surface under the pointer started when a button was pressed. */
/* Two numbers. For want of these two numbers, windows ignored you if you moved the mouse with any
 * confidence. The old wlroots knew. It said nothing. It just watched. */
static double held_x, held_y;

static void pointer_moved(uint32_t time)
{
    if (grab.window) {
        continue_grab();
        return;
    }
    /* While a button is held, the pointer belongs to what was clicked, even outside it. Otherwise
     * a quick drag slips off the title bar. Dragging files or text does look for what is below. */
    if (seat->pointer_state.button_count && seat->pointer_state.focused_surface && !seat->drag) {
        wlr_seat_pointer_notify_motion(seat, time, cursor->x - held_x, cursor->y - held_y);
        return;
    }
    uint32_t edges;
    if (!seat->pointer_state.button_count && edge_under_pointer(&edges)) {
        wlr_cursor_set_xcursor(cursor, cursor_theme, resize_cursor(edges));
        wlr_seat_pointer_clear_focus(seat);
        return;
    }
    struct wlr_surface *surface;
    double x, y;
    window_under_pointer(&surface, &x, &y);
    if (surface) {
        wlr_seat_pointer_notify_enter(seat, surface, x, y);
        wlr_seat_pointer_notify_motion(seat, time, x, y);
    } else {
        wlr_cursor_set_xcursor(cursor, cursor_theme, "left_ptr");
        wlr_seat_pointer_clear_focus(seat);
    }
}

static void cursor_motion(struct wl_listener *listener, void *data)
{
    struct wlr_pointer_motion_event *event = data;
    wlr_cursor_move(cursor, &event->pointer->base, event->delta_x, event->delta_y);
    pointer_moved(event->time_msec);
}

static void cursor_motion_absolute(struct wl_listener *listener, void *data)
{
    struct wlr_pointer_motion_absolute_event *event = data;
    wlr_cursor_warp_absolute(cursor, &event->pointer->base, event->x, event->y);
    pointer_moved(event->time_msec);
}

static void cursor_button(struct wl_listener *listener, void *data)
{
    struct wlr_pointer_button_event *event = data;
    super_tapped = false;
    if (event->state == WL_POINTER_BUTTON_STATE_RELEASED && grab.window) {
        finish_grab();
        if (grab.swallow_release) { /* the window never saw the press */
            pointer_moved(event->time_msec);
            return;
        }
    }
    if (event->state == WL_POINTER_BUTTON_STATE_PRESSED) {
        struct wlr_surface *surface;
        double x = 0, y = 0;
        struct window *w = window_under_pointer(&surface, &x, &y);
        if (menu_visible && w != menu && !(w && w == notice)) { /* clicking away closes the menu */
            show_menu(false);
            return;
        }
        press_x = cursor->x;
        press_y = cursor->y;
        if (!seat->pointer_state.button_count) {
            held_x = cursor->x - x;
            held_y = cursor->y - y;
        }
        uint32_t edge;
        struct window *resized = edge_under_pointer(&edge);
        if (resized && event->button == BTN_LEFT) {
            focus(resized);
            start_grab(resized, true, edge, true);
            return;
        }
        if (!w && !surface && event->button == BTN_LEFT) {
            show_menu(true);
            return;
        }
        if (w && w != notice) /* a notification never takes the keyboard */
            focus(w);
        struct wlr_keyboard *keyboard = wlr_seat_get_keyboard(seat);
        if (w && w != menu && w != notice && keyboard && (wlr_keyboard_get_modifiers(keyboard) & WLR_MODIFIER_LOGO)) {
            /* Super+drag works anywhere in a window; resizing moves the nearest corner. */
            uint32_t edges = (cursor->x < w->box.x + w->box.width / 2 ? WLR_EDGE_LEFT : WLR_EDGE_RIGHT) |
                             (cursor->y < w->box.y + w->box.height / 2 ? WLR_EDGE_TOP : WLR_EDGE_BOTTOM);
            if (event->button == BTN_LEFT || event->button == BTN_RIGHT)
                start_grab(w, event->button == BTN_RIGHT, edges, true);
            return;
        }
    }
    wlr_seat_pointer_notify_button(seat, event->time_msec, event->button, event->state);
    if (event->state == WL_POINTER_BUTTON_STATE_RELEASED && !seat->pointer_state.button_count)
        pointer_moved(event->time_msec); /* it may have ended up over something else */
}

static void cursor_axis(struct wl_listener *listener, void *data)
{
    struct wlr_pointer_axis_event *event = data;
    wlr_seat_pointer_notify_axis(seat, event->time_msec, event->orientation, event->delta,
                                 event->delta_discrete, event->source, event->relative_direction);
}

static void cursor_frame(struct wl_listener *listener, void *data)
{
    wlr_seat_pointer_notify_frame(seat);
}

static void request_cursor(struct wl_listener *listener, void *data)
{
    struct wlr_seat_pointer_request_set_cursor_event *event = data;
    if (event->seat_client == seat->pointer_state.focused_client)
        wlr_cursor_set_surface(cursor, event->surface, event->hotspot_x, event->hotspot_y);
}

static void request_cursor_shape(struct wl_listener *listener, void *data)
{
    struct wlr_cursor_shape_manager_v1_request_set_shape_event *event = data;
    if (event->seat_client == seat->pointer_state.focused_client)
        wlr_cursor_set_xcursor(cursor, cursor_theme, wlr_cursor_shape_v1_name(event->shape));
}

/* --- copy, paste and drag ------------------------------------------------ */

static void request_selection(struct wl_listener *listener, void *data)
{
    struct wlr_seat_request_set_selection_event *event = data;
    wlr_seat_set_selection(seat, event->source, event->serial);
}

static void request_primary_selection(struct wl_listener *listener, void *data)
{
    struct wlr_seat_request_set_primary_selection_event *event = data;
    wlr_seat_set_primary_selection(seat, event->source, event->serial);
}

static void request_start_drag(struct wl_listener *listener, void *data)
{
    struct wlr_seat_request_start_drag_event *event = data;
    if (wlr_seat_validate_pointer_grab_serial(seat, event->origin, event->serial))
        wlr_seat_start_pointer_drag(seat, event->drag, event->serial);
    else
        wlr_data_source_destroy(event->drag->source);
}

static void start_drag(struct wl_listener *listener, void *data)
{
    struct wlr_drag *drag = data;
    if (drag->icon) {
        struct wlr_scene_tree *icon = wlr_scene_drag_icon_create(layers[LAYER_DRAG], drag->icon);
        wlr_scene_node_set_position(&icon->node, cursor->x, cursor->y);
    }
}

/* --- wallpaper ---------------------------------------------------------- */

struct picture {
    struct wlr_buffer base;
    uint32_t *pixels;
    uint32_t format;
};

static void picture_destroy(struct wlr_buffer *buffer)
{
    struct picture *p = wl_container_of(buffer, p, base);
    free(p->pixels);
    free(p);
}

static bool picture_begin(struct wlr_buffer *buffer, uint32_t flags, void **data,
                          uint32_t *format, size_t *stride)
{
    struct picture *p = wl_container_of(buffer, p, base);
    if (flags & WLR_BUFFER_DATA_PTR_ACCESS_WRITE)
        return false;
    *data = p->pixels;
    *format = p->format;
    *stride = buffer->width * 4;
    return true;
}

static void picture_end(struct wlr_buffer *buffer)
{
}

static const struct wlr_buffer_impl picture_impl = {
    .destroy = picture_destroy,
    .begin_data_ptr_access = picture_begin,
    .end_data_ptr_access = picture_end,
};

/* Takes over the pixels. */
static struct wlr_scene_buffer *show_picture(uint32_t *pixels, int width, int height, uint32_t format)
{
    struct picture *p = calloc(1, sizeof *p);
    p->pixels = pixels;
    p->format = format;
    wlr_buffer_init(&p->base, &picture_impl, width, height);
    struct wlr_scene_buffer *shown = wlr_scene_buffer_create(layers[LAYER_BACKGROUND], &p->base);
    wlr_buffer_drop(&p->base);
    return shown;
}

/* The file is a width and a height, then premultiplied ARGB pixels. */
static uint32_t *read_picture(const char *path, uint32_t size[2])
{
    uint32_t *pixels = NULL;
    FILE *file = fopen(path, "rb");
    if (!file)
        return NULL;
    if (fread(size, 8, 1, file) == 1 && size[0] && size[1] && size[0] <= 8192 && size[1] <= 8192) {
        size_t count = (size_t)size[0] * size[1];
        pixels = malloc(count * 4);
        if (pixels && fread(pixels, 4, count, file) != count) {
            free(pixels);
            pixels = NULL;
        }
    }
    fclose(file);
    return pixels;
}

/* Mix two pixels: share is how much of b to use, from 0 to 256. */
static uint32_t mix(uint32_t a, uint32_t b, uint32_t share)
{
    uint32_t odd = ((a & 0xff00ff) * (256 - share) + (b & 0xff00ff) * share) >> 8;
    uint32_t even = ((a >> 8) & 0xff00ff) * (256 - share) + ((b >> 8) & 0xff00ff) * share;
    return (odd & 0xff00ff) | (even & 0xff00ff00);
}

/* The theme is one word, in a file that is written before the desktop starts. */
static uint32_t *read_wallpaper(uint32_t size[2])
{
    char path[256], theme[16] = "standard";
    const char *folder = getenv("XDG_RUNTIME_DIR");
    snprintf(path, sizeof path, "%s/theme", folder ? folder : "/run");
    FILE *file = fopen(path, "r");
    if (file) {
        if (fscanf(file, "%15[a-z]", theme) != 1)
            strcpy(theme, "standard");
        fclose(file);
    }
    snprintf(path, sizeof path, WALLPAPER_FILE, theme);
    uint32_t *pixels = read_picture(path, size);
    if (!pixels) {
        snprintf(path, sizeof path, WALLPAPER_FILE, "standard");
        pixels = read_picture(path, size);
    }
    return pixels;
}

static bool new_theme;

/* Fill the screen with the wallpaper, cutting off whatever does not fit its shape.
 * It is resized once, here, so that drawing the desktop never has to. */
static void fit_wallpaper(void)
{
    if (new_theme || !wallpaper || wallpaper->buffer->width != screen.width || wallpaper->buffer->height != screen.height) {
        uint32_t size[2], *source = read_wallpaper(size);
        uint32_t *pixels = source ? malloc((size_t)screen.width * screen.height * 4) : NULL;
        if (!pixels) {
            free(source);
            return;
        }
        double scale = (double)size[0] / screen.width;
        if (scale > (double)size[1] / screen.height)
            scale = (double)size[1] / screen.height;
        double left = (size[0] - screen.width * scale) / 2, top = (size[1] - screen.height * scale) / 2;
        for (int y = 0; y < screen.height; y++) {
            double at_y = fmax(0, top + (y + 0.5) * scale - 0.5);
            uint32_t row = at_y, below = row + 1 < size[1] ? row + 1 : row, down = (at_y - row) * 256;
            for (int x = 0; x < screen.width; x++) {
                double at_x = fmax(0, left + (x + 0.5) * scale - 0.5);
                uint32_t column = at_x, next = column + 1 < size[0] ? column + 1 : column;
                uint32_t across = (at_x - column) * 256;
                const uint32_t *a = source + (size_t)row * size[0], *b = source + (size_t)below * size[0];
                pixels[(size_t)y * screen.width + x] =
                    mix(mix(a[column], a[next], across), mix(b[column], b[next], across), down);
            }
        }
        free(source);
        if (wallpaper)
            wlr_scene_node_destroy(&wallpaper->node);
        wallpaper = show_picture(pixels, screen.width, screen.height, DRM_FORMAT_XRGB8888);
    }
    wlr_scene_node_set_position(&wallpaper->node, screen.x, screen.y);
}

/* SIGUSR2: someone picked another theme. */
static int redecorate(int signal, void *data)
{
    if (screen_output) {
        new_theme = true;
        fit_wallpaper();
        new_theme = false;
    }
    return 0;
}

/* --- screens ------------------------------------------------------------ */

/* The first screen holds the desktop. Others stay on but only show the background. */
static void screens_changed(struct wl_listener *listener, void *data)
{
    struct wlr_output *first = wlr_output_layout_get_center_output(layout);
    if (!screen_output || !wlr_output_layout_get(layout, screen_output))
        screen_output = first;
    if (!screen_output)
        return;
    struct wlr_box all;
    wlr_output_layout_get_box(layout, NULL, &all);
    wlr_output_layout_get_box(layout, screen_output, &screen);
    wlr_scene_node_set_position(&backdrop->node, all.x, all.y);
    wlr_scene_rect_set_size(backdrop, all.width, all.height);
    fit_wallpaper();
    place_notice();

    /* Keep every window reachable when the screen changes size. */
    struct window *w;
    wl_list_for_each(w, &windows, link) {
        if (w->fullscreen)
            set_box(w, screen);
        else if (w->fill != FILL_NONE)
            set_fill(w, w->fill);
        else if (w == menu || w->box.x >= screen.x + screen.width || w->box.y >= screen.y + screen.height)
            place_new(w);
    }
}

static void output_frame(struct wl_listener *listener, void *data)
{
    struct output *o = wl_container_of(listener, o, frame);
    struct wlr_scene_output *scene_output = wlr_scene_get_scene_output(scene, o->wlr);
    wlr_scene_output_commit(scene_output, NULL);
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    wlr_scene_output_send_frame_done(scene_output, &now);
}

static void output_request_state(struct wl_listener *listener, void *data)
{
    struct output *o = wl_container_of(listener, o, request_state);
    const struct wlr_output_event_request_state *event = data;
    wlr_output_commit_state(o->wlr, event->state);
}

static void output_destroy(struct wl_listener *listener, void *data)
{
    struct output *o = wl_container_of(listener, o, destroy);
    if (screen_output == o->wlr)
        screen_output = NULL;
    wl_list_remove(&o->frame.link);
    wl_list_remove(&o->request_state.link);
    wl_list_remove(&o->destroy.link);
    free(o);
}

static void new_output(struct wl_listener *listener, void *data)
{
    struct wlr_output *wlr = data;
    wlr_output_init_render(wlr, allocator, renderer);
    struct wlr_output_state state;
    wlr_output_state_init(&state);
    wlr_output_state_set_enabled(&state, true);
    struct wlr_output_mode *mode = wlr_output_preferred_mode(wlr);
    if (mode)
        wlr_output_state_set_mode(&state, mode);
    if (!wlr_output_commit_state(wlr, &state))
        wlr_log(WLR_ERROR, "could not turn on screen %s", wlr->name);
    wlr_output_state_finish(&state);

    struct output *o = calloc(1, sizeof *o);
    o->wlr = wlr;
    LISTEN(&wlr->events.frame, &o->frame, output_frame);
    LISTEN(&wlr->events.request_state, &o->request_state, output_request_state);
    LISTEN(&wlr->events.destroy, &o->destroy, output_destroy);

    /* The scene needs the output before the layout reports the change. */
    struct wlr_scene_output *scene_output = wlr_scene_output_create(scene, wlr);
    struct wlr_output_layout_output *place = wlr_output_layout_add_auto(layout, wlr);
    wlr_scene_output_layout_add_output(scene_layout, place, scene_output);
}

/* --- start -------------------------------------------------------------- */

static int describe(int signal_number, void *data)
{
    struct window *w;
    fprintf(stderr, "STATE workspace=%d menu=%s windows=%d volume=%s notice=%s\n", workspace,
            menu_visible ? "shown" : menu ? "hidden" : "missing", wl_list_length(&windows) - !!menu,
            volume.notice->node.enabled ? "shown" : "hidden",
            notice && notice->frame->node.enabled ? "shown" : "hidden");
    wl_list_for_each(w, &windows, link)
        if (w != menu)
            fprintf(stderr, "WINDOW %s workspace=%d box=%d,%d,%dx%d fill=%d%s%s id=%s\n",
                    w->xdg ? "wayland" : "x11", w->workspace,
                    w->box.x, w->box.y, w->box.width, w->box.height, w->fill,
                    w == focused ? " focused" : "",
                    w->fullscreen ? " fullscreen" : "",
                    (w->xdg ? w->xdg->app_id : w->x11->class) ?: "?");
    fprintf(stderr, "END\n");
    return 0;
}

static int open_search(int signal_number, void *data)
{
    show_menu(signal_number == SIGRTMIN);
    return 0;
}

/* Back from another console, such as the lock screen: the keyboards are new, so say again who
 * they are for. */
static void session_changed(struct wl_listener *listener, void *data)
{
    super_tapped = false;
    if (session->active) {
        focus(NULL);
        focus_most_recent();
    } else {
        menu_visible = false;
        refresh();
    }
}

static int stop(int signal_number, void *data)
{
    wl_display_terminate(display);
    return 0;
}

int main(void)
{
    static struct wl_listener on_output, on_input, on_toplevel, on_popup, on_decoration,
        on_layout, on_motion, on_motion_absolute, on_button, on_axis, on_frame, on_cursor,
        on_cursor_shape, on_selection, on_primary, on_request_drag, on_drag, on_x11, on_x11_ready,
        on_session;

    wlr_log_init(getenv("DEBLOAT_LOG") ? WLR_INFO : WLR_ERROR, NULL);
    wl_list_init(&windows);
    wl_list_init(&focus_order);

    display = wl_display_create();
    loop = wl_display_get_event_loop(display);
    wl_event_loop_add_signal(loop, SIGUSR1, describe, NULL);
    wl_event_loop_add_signal(loop, SIGUSR2, redecorate, NULL);
    wl_event_loop_add_signal(loop, SIGRTMIN, open_search, NULL);
    wl_event_loop_add_signal(loop, SIGRTMIN + 1, open_search, NULL);
    wl_event_loop_add_signal(loop, SIGTERM, stop, NULL);
    wl_event_loop_add_signal(loop, SIGINT, stop, NULL);

    if (!(backend = wlr_backend_autocreate(loop, &session)) ||
        !(renderer = wlr_renderer_autocreate(backend)) ||
        !(allocator = wlr_allocator_autocreate(backend, renderer))) {
        fprintf(stderr, "debloat-desktop: no usable screen\n");
        return 1;
    }
    wlr_renderer_init_wl_display(renderer, display);
    if (session)
        LISTEN(&session->events.active, &on_session, session_changed);

    struct wlr_compositor *compositor = wlr_compositor_create(display, 5, renderer);
    wlr_subcompositor_create(display);
    wlr_data_device_manager_create(display);
    wlr_primary_selection_v1_device_manager_create(display);
    wlr_viewporter_create(display);
    wlr_single_pixel_buffer_manager_v1_create(display);
    wlr_fractional_scale_manager_v1_create(display, 1);
    wlr_presentation_create(display, backend, 2);

    /* Apps drawing with the graphics card hand over pictures it may still be working on. With this,
     * they say when each one is finished, and the desktop waits. NVIDIA's driver counts on it:
     * without it, half-drawn pictures flicker on the screen. */
    /* NVIDIA. NVIDIA. Every other driver on Earth finishes the picture and THEN hands it over.
     * This one hands you a half-eaten frame and calls it 'explicit synchronization'. Flickering
     * black garbage, in Discord, because of a missing handshake. May your fans always rattle. */
    bool waits = renderer->features.timeline && backend->features.timeline &&
        wlr_linux_drm_syncobj_manager_v1_create(display, 1, wlr_renderer_get_drm_fd(renderer));
    fprintf(stderr, "debloat-desktop: %s\n",
            waits ? "waits for the graphics card" : "cannot wait for the graphics card");

    layout = wlr_output_layout_create(display);
    wlr_xdg_output_manager_v1_create(display, layout);
    LISTEN(&layout->events.change, &on_layout, screens_changed);
    LISTEN(&backend->events.new_output, &on_output, new_output);

    scene = wlr_scene_create();
    scene_layout = wlr_scene_attach_output_layout(scene, layout);
    for (int i = 0; i < LAYER_COUNT; i++)
        layers[i] = wlr_scene_tree_create(&scene->tree);
    backdrop = wlr_scene_rect_create(layers[LAYER_BACKGROUND], 0, 0, BACKGROUND);
    make_volume();

    struct wlr_xdg_shell *shell = wlr_xdg_shell_create(display, 6);
    LISTEN(&shell->events.new_toplevel, &on_toplevel, new_xdg_toplevel);
    LISTEN(&shell->events.new_popup, &on_popup, new_xdg_popup);
    struct wlr_xdg_decoration_manager_v1 *decorations = wlr_xdg_decoration_manager_v1_create(display);
    LISTEN(&decorations->events.new_toplevel_decoration, &on_decoration, new_decoration);
    wlr_server_decoration_manager_set_default_mode(wlr_server_decoration_manager_create(display),
                                                   WLR_SERVER_DECORATION_MANAGER_MODE_CLIENT);

    cursor = wlr_cursor_create();
    wlr_cursor_attach_output_layout(cursor, layout);
    cursor_theme = wlr_xcursor_manager_create(NULL, 24);
    LISTEN(&cursor->events.motion, &on_motion, cursor_motion);
    LISTEN(&cursor->events.motion_absolute, &on_motion_absolute, cursor_motion_absolute);
    LISTEN(&cursor->events.button, &on_button, cursor_button);
    LISTEN(&cursor->events.axis, &on_axis, cursor_axis);
    LISTEN(&cursor->events.frame, &on_frame, cursor_frame);
    LISTEN(&wlr_cursor_shape_manager_v1_create(display, 1)->events.request_set_shape,
           &on_cursor_shape, request_cursor_shape);

    seat = wlr_seat_create(display, "seat0");
    wlr_seat_set_capabilities(seat, WL_SEAT_CAPABILITY_POINTER | WL_SEAT_CAPABILITY_KEYBOARD);
    LISTEN(&backend->events.new_input, &on_input, new_input);
    LISTEN(&seat->events.request_set_cursor, &on_cursor, request_cursor);
    LISTEN(&seat->events.request_set_selection, &on_selection, request_selection);
    LISTEN(&seat->events.request_set_primary_selection, &on_primary, request_primary_selection);
    LISTEN(&seat->events.request_start_drag, &on_request_drag, request_start_drag);
    LISTEN(&seat->events.start_drag, &on_drag, start_drag);

    /* Started only when the first X11 app appears. */
    if ((xwayland = wlr_xwayland_create(display, compositor, true))) {
        LISTEN(&xwayland->events.new_surface, &on_x11, new_x11_surface);
        LISTEN(&xwayland->events.ready, &on_x11_ready, xwayland_ready);
        setenv("DISPLAY", xwayland->display_name, true);
    }

    const char *socket = wl_display_add_socket_auto(display);
    if (!socket || !wlr_backend_start(backend)) {
        fprintf(stderr, "debloat-desktop: could not start\n");
        return 1;
    }
    setenv("WAYLAND_DISPLAY", socket, true);
    setenv("XDG_SESSION_TYPE", "wayland", true);
    setenv("XDG_CURRENT_DESKTOP", "Debloat", true);
    wlr_cursor_set_xcursor(cursor, cursor_theme, "left_ptr");
    show_menu(true); /* start with the search open, so nobody meets a blank screen */

    wl_display_run(display);

    if (session)
        wl_list_remove(&on_session.link);
    wl_display_destroy_clients(display);
    if (xwayland) {
        /* Logging out CRASHED because two listeners were still in a list. We were LEAVING. The
         * building was CLOSING. And it threw itself down the stairs over paperwork. */
        wl_list_remove(&on_x11.link); /* wlroots insists that nobody is listening any more */
        wl_list_remove(&on_x11_ready.link);
        wlr_xwayland_destroy(xwayland);
    }
    return 0;
}

