# Back up drives to USB

Use a comma build with `UsbDriveBackup` from `cristianku/sunnypilot:speed-limits`. The generated testing branch picks this up at its next setup. No Internet connection is needed for copying.

1. Connect one USB drive to the side data port. It must have one available ext4 filesystem. A second FAT partition is fine. A new exFAT stick needs to be prepared separately. The comma never formats it. This uses the port otherwise occupied by Chestnut.
2. While parked, turn on **sunnylink › Developer › Back Up Drives to USB** (off by default). Leave it on during downloads. The comma polls every ten seconds while powered, on and off the road. The first catch-up includes earlier segments still in internal storage, oldest first.
3. In **Smart Speed › comma**, check the USB status and use **Download new drives**. The server reads both stores over SSH, preferring a complete internal segment over its USB duplicate. A trip can start on USB and end on internal storage. The usual five-minute minimum still applies to automatic downloads. The archive itself includes short trips.
4. Before removing the drive, finish any download, turn the switch off and wait for **USB backup off** in the comma panel. Switching off unmounts the archive. Re-enable after swapping drives.

The archive contains `SmartSpeed/<route>--<segment>/{fcamera.hevc,ecamera.hevc,rlog.zst,qlog.zst}`. The cabin camera is excluded. Logger locks keep open segments out. Each completed folder appears only after size checks and a disk flush. Interrupted temporary copies are retried while the source exists.

**USB full** means there is not enough available space for the next segment plus 64 MiB. The archive stays readable. The comma keeps recording internally and can still evict old unarchived segments. Downloading does not delete backups. Free space on another computer after checking the download, or swap drives. Copying resumes from what remains internally. **USB backup paused** means a write, mount or connection failed; check the device and filesystem. A missing USB status can indicate an older build.
