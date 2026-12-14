use anyhow::Result;
use async_trait::async_trait;
use std::path::PathBuf;
use std::sync::Arc;
use storage_util::io_ring::AsyncIoRing;
use uvm_ublk::{IOBuffer, UVMUblkTarget, UblkDescOperation};

use crate::{BasicCowConfig, BasicCowTarget};

pub struct LoopConfig {
    pub backing: PathBuf,
    pub direct_io: bool,
    pub read_only: bool,
}

pub struct LoopTarget {
    target: Arc<BasicCowTarget>,
    read_only: bool,
}

impl LoopTarget {
    pub fn new(config: &LoopConfig) -> Result<Self> {
        let target = BasicCowTarget::new(&BasicCowConfig {
            origin: config.backing.clone(),
            cow: config.backing.clone(),
            origin_dio: config.direct_io,
            cow_dio: config.direct_io,
            chunksize_kb: 64,
        })?;
        Ok(Self {
            target: Arc::new(target),
            read_only: config.read_only,
        })
    }
}

#[async_trait(?Send)]
impl UVMUblkTarget for LoopTarget {
    const DEV_NAME: &str = "asdax-loop";

    async fn init(&self, qid: u16, ring: &AsyncIoRing) -> Result<()> {
        self.target.init(qid, ring).await
    }

    fn per_slot_extra_buf_len(&self) -> Option<usize> {
        self.target.per_slot_extra_buf_len()
    }

    fn ublk_dev_params(&self, dev_info: &ublk_sys::ublksrv_ctrl_dev_info) -> ublk_sys::ublk_params {
        let mut params = self.target.ublk_dev_params(dev_info);
        if self.read_only {
            params.basic.attrs |= ublk_sys::UBLK_ATTR_READ_ONLY;
        }
        params
    }

    async fn handle_io_request(
        self: &Arc<Self>,
        qid: u16,
        tag: u16,
        io_desc: ublk_sys::ublksrv_io_desc,
        buf: &mut IOBuffer,
        extra_buf: Option<&mut IOBuffer>,
        io_ring: &AsyncIoRing,
    ) -> i32 {
        if self.read_only
            && matches!(
                UblkDescOperation::try_from(io_desc.op_flags & 0xff),
                Ok(UblkDescOperation::Write
                    | UblkDescOperation::Discard
                    | UblkDescOperation::WriteZeroes)
            )
        {
            return -libc::EROFS;
        }
        self.target
            .handle_io_request(qid, tag, io_desc, buf, extra_buf, io_ring)
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn read_only_loop_marks_device_read_only() {
        let path = std::env::temp_dir().join(format!("asdax-loop-params-{}", std::process::id()));
        std::fs::File::create(&path).unwrap().set_len(8192).unwrap();
        let target = LoopTarget::new(&LoopConfig {
            backing: path.clone(),
            direct_io: false,
            read_only: true,
        })
        .unwrap();
        let dev_info = ublk_sys::ublksrv_ctrl_dev_info {
            max_io_buf_bytes: 512 * 1024,
            ..Default::default()
        };
        let params = target.ublk_dev_params(&dev_info);
        assert_ne!(params.basic.attrs & ublk_sys::UBLK_ATTR_READ_ONLY, 0);
        assert_eq!(params.basic.dev_sectors, 16);
        assert_eq!(params.basic.max_sectors, 1024);
        std::fs::remove_file(path).unwrap();
    }
}
