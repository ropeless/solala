const CLICK_TOLERANCE = 5; // CSS pixels

// NiceGUI imports this default export when it registers the component.
//noinspection JSUnusedGlobalSymbols
export default {
    // Vue compiles these template attributes when the component mounts.
    //noinspection HtmlUnknownAttribute
    template: `
        <div class="control-lock">
            <span class="control-lock-caption">Controls</span>
            <!--suppress HtmlUnknownAttribute -->
            <div class="control-lock-track" ref="track"
                 role="img" :aria-label="locked ? 'Controls locked' : 'Controls unlocked'"
                 @pointerdown="start" @pointermove="move" @pointerup="finish"
                 @pointercancel="cancel" @lostpointercapture="cancel">
                <!--suppress HtmlUnknownAttribute -->
                <span class="control-lock-label" aria-hidden="true">{{ locked ? 'Locked' : 'Unlocked' }}</span>
                <span class="control-lock-thumb-travel" aria-hidden="true">
                    <!--suppress HtmlUnknownAttribute -->
                    <span class="control-lock-thumb"
                          :style="{ left: thumbPosition + '%', transform: 'translateX(-' + thumbPosition + '%)', transition: gesture && 'none' }"></span>
                </span>
            </div>
        </div>`,
    props: { locked: { type: Boolean, default: true } },
    emits: ['lock-request'],
    data() {
        return { gesture: null, dragPosition: 0, confirmationTimer: null };
    },
    computed: {
        // Used by the template binding above.
        //noinspection JSUnusedGlobalSymbols
        thumbPosition() {
            if (this.gesture !== null || this.confirmationTimer !== null) return this.dragPosition;
            return this.locked ? 0 : 100;
        },
    },
    watch: {
        locked() {
            this.gesture = null;
            this.clearConfirmation();
        },
    },
    beforeUnmount() {
        this.clearConfirmation();
    },
    methods: {
        clearConfirmation() {
            clearTimeout(this.confirmationTimer);
            this.confirmationTimer = null;
        },
        start(event) {
            if (!event.isPrimary || event.button !== 0 || this.gesture !== null || this.confirmationTimer !== null) return;
            const track = this.$refs.track;
            const travelWidth = track.querySelector('.control-lock-thumb-travel')?.clientWidth ?? track.clientWidth;
            const thumbWidth = track.querySelector('.control-lock-thumb')?.offsetWidth ?? 0;
            this.gesture = {
                id: event.pointerId,
                x: event.clientX,
                y: event.clientY,
                moved: false,
                swipeThreshold: track.clientWidth * 0.3,
                thumbTravel: Math.max(1, travelWidth - thumbWidth),
            };
            this.dragPosition = this.locked ? 0 : 100;
            track.setPointerCapture(event.pointerId);
        },
        move(event) {
            const gesture = this.gesture;
            if (gesture === null || event.pointerId !== gesture.id) return;
            const dx = event.clientX - gesture.x;
            const dy = event.clientY - gesture.y;
            if (Math.max(Math.abs(dx), Math.abs(dy)) > CLICK_TOLERANCE) gesture.moved = true;
            const offset = dx / gesture.thumbTravel * 100;
            const start = this.locked ? 0 : 100;
            this.dragPosition = Math.min(100, Math.max(0, start + offset));
        },
        finish(event) {
            const gesture = this.gesture;
            if (gesture === null || event.pointerId !== gesture.id) return;
            this.move(event);
            this.gesture = null;
            const dx = event.clientX - gesture.x;
            const dy = event.clientY - gesture.y;
            const lockClick = !this.locked && !gesture.moved;
            const swipe = Math.abs(dx) >= gesture.swipeThreshold && Math.abs(dx) > Math.abs(dy)
                && (this.locked ? dx > 0 : dx < 0);
            if (!lockClick && !swipe) return;

            if (lockClick) this.dragPosition = 0;
            // Hold the thumb position while the server confirms the requested state.
            this.confirmationTimer = setTimeout(this.clearConfirmation, 1000);
            this.$emit('lock-request', lockClick || dx < 0);
        },
        cancel(event) {
            if (this.gesture?.id === event.pointerId) this.gesture = null;
        },
    },
};
