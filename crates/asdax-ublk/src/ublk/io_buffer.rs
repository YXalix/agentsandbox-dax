//! Vendored from the AgentENV `uvm-ublk` crate (MIT, see crate LICENSE).
use anyhow::{anyhow, bail, Context, Result};
use std::alloc::{alloc, dealloc, Layout};
use std::cell::OnceCell;
use std::rc::Rc;

use crate::uring::AsyncIoRing;

pub struct AutoRegBuffer {
    inner: Rc<AutoRegBufferInner>,
}

struct AutoRegBufferInner {
    data: ublk_sys::ublk_auto_buf_reg,
    pub ring: AsyncIoRing,
    /// The size of this buffer, it will be filled according to
    /// [ublk_sys::ublksrv_io_desc] after ublk server get IO request.
    size: usize,
}

impl Drop for AutoRegBufferInner {
    fn drop(&mut self) {
        let _ = self.ring.release_sparse_buffer_index(self.data.index as _);
    }
}

impl AutoRegBuffer {
    pub async fn new(ring: AsyncIoRing, size: usize) -> Result<Self> {
        let data = ublk_sys::ublk_auto_buf_reg {
            index: ring
                .occupy_sparse_buffer_index()
                .context("get sparse buf index")? as u16,
            flags: 0,
            ..Default::default()
        };
        Ok(Self {
            inner: Rc::new(AutoRegBufferInner { data, ring, size }),
        })
    }

    pub fn as_ublk_auto_buf_reg(&self) -> &ublk_sys::ublk_auto_buf_reg {
        &self.inner.data
    }
}

pub struct UserBufferInner {
    ptr: *mut u8,
    layout: Layout,
    /// The index within io uring
    buf_idx: OnceCell<u32>,
    pub ring: AsyncIoRing,
}

impl UserBufferInner {
    pub async fn new(ring: AsyncIoRing, size: usize, align: usize) -> Result<Self> {
        let layout = Layout::from_size_align(size, align).context("invalid layout")?;
        if layout.size() == 0 {
            bail!("UserBufferInner size cannot be zero");
        }
        let ptr = unsafe { alloc(layout) };
        if ptr.is_null() {
            bail!("allocate UserBufferInner failed, size = {size} align = {align}");
        }
        let mut this = Self {
            ptr,
            layout,
            buf_idx: OnceCell::new(),
            ring: ring.clone(),
        };
        // register the buffer to io ring
        let idx = ring.register_buffer(this.as_mut())?;
        this.buf_idx
            .set(idx)
            .map_err(|_| anyhow!("cannot set buf_idx of UserBufferInner"))?;
        Ok(this)
    }

    /// Return a **mutable** sub slice started from `offset`, and len = `len`.
    ///
    /// # Panic
    /// Panic if try to access a sub slice out of range.
    ///
    /// # Safety
    /// Users should make sure there at most one that access the sub slice in the requested range.
    #[allow(clippy::mut_from_ref)]
    pub fn subslice_mut(&self, offset: u64, len: usize) -> &mut [u8] {
        let offset = offset as usize;
        assert!(
            offset + len <= self.len(),
            "offset {offset} len = {len} out of range"
        );
        unsafe {
            let ptr = self.ptr.add(offset);
            std::slice::from_raw_parts_mut(ptr, len)
        }
    }

    /// Return a sub slice started from `offset`, span `len`.
    ///
    /// # Panic
    /// Panic if try to access a sub slice out of range.
    ///
    /// # Safety
    /// Users should make sure there are no others that mutablely access
    /// the requested range via [subslice_mut](Self::subslice_mut).
    pub fn subslice(&self, offset: u64, len: usize) -> &[u8] {
        let offset = offset as usize;
        assert!(
            offset + len <= self.len(),
            "offset {offset} len = {len} out of range"
        );
        unsafe {
            let ptr = self.ptr.add(offset);
            std::slice::from_raw_parts(ptr as _, len)
        }
    }

    pub fn len(&self) -> usize {
        self.layout.size()
    }
}

impl Drop for UserBufferInner {
    fn drop(&mut self) {
        if self.layout.size() != 0 {
            unsafe {
                dealloc(self.ptr, self.layout);
            }
        }
        if let Some(buf_idx) = self.buf_idx.get().cloned() {
            let _ = self.ring.unregister_buffer(buf_idx);
        }
    }
}

impl AsMut<[u8]> for UserBufferInner {
    fn as_mut(&mut self) -> &mut [u8] {
        unsafe { std::slice::from_raw_parts_mut(self.ptr, self.layout.size()) }
    }
}

/// A buffer that has been registered into io uring,
/// and setup its alignment, suitable for IO request.
pub struct UserBuffer {
    inner: Rc<UserBufferInner>,
}

impl UserBuffer {
    pub async fn new(ring: AsyncIoRing, size: usize, align: usize) -> Result<Self> {
        let inner = UserBufferInner::new(ring, size, align).await?;
        Ok(Self {
            inner: Rc::new(inner),
        })
    }

    /// Return a **mutable** sub slice started from `offset`, and len = `len`.
    ///
    /// # Panic
    /// Panic if try to access a sub slice out of range.
    ///
    /// # Safety
    /// Users should make sure there at most one that access the sub slice in the requested range.
    #[allow(clippy::mut_from_ref)]
    pub fn subslice_mut(&self, offset: u64, len: usize) -> &mut [u8] {
        self.inner.subslice_mut(offset, len)
    }

    /// Return a sub slice started from `offset`, span `len`.
    ///
    /// # Panic
    /// Panic if try to access a sub slice out of range.
    ///
    /// # Safety
    /// Users should make sure there are no others that mutablely access
    /// the requested range via [subslice_mut](Self::subslice_mut).
    pub fn subslice(&self, offset: u64, len: usize) -> &[u8] {
        self.inner.subslice(offset, len)
    }

    pub fn len(&self) -> usize {
        self.inner.len()
    }

    pub fn is_empty(&self) -> bool {
        self.inner.len() == 0
    }

    // SAFETY: after the UserBuffer has successfully created, it must
    // register the buffer into uring.
    pub fn uring_buf_idx(&self) -> u16 {
        self.inner.buf_idx.get().cloned().unwrap() as u16
    }
}

pub enum IOBuffer {
    /// The UBLK_F_AUTO_BUF_REG feature of ublk
    AutoReg(AutoRegBuffer),
    /// User buffer means allocated at user space, and registered into io uring
    User(UserBuffer),
}

impl IOBuffer {
    pub fn uring_buf_idx(&self) -> u16 {
        match self {
            IOBuffer::AutoReg(auto_buf) => auto_buf.inner.data.index,
            IOBuffer::User(user_buf) => user_buf.uring_buf_idx(),
        }
    }

    pub fn len(&self) -> usize {
        match self {
            IOBuffer::AutoReg(auto_buf) => auto_buf.inner.size,
            IOBuffer::User(user_buf) => user_buf.len(),
        }
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn ring(&self) -> &AsyncIoRing {
        match self {
            Self::AutoReg(auto_buf) => &auto_buf.inner.ring,
            Self::User(user_buf) => &user_buf.inner.ring,
        }
    }
}
